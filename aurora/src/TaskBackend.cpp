#include "TaskBackend.h"

#include <QCryptographicHash>
#include <QDate>
#include <QDateTime>
#include <QDir>
#include <QJsonArray>
#include <QJsonDocument>
#include <QNetworkCookie>
#include <QNetworkCookieJar>
#include <QNetworkRequest>
#include <QRegularExpression>
#include <QSet>
#include <QSqlError>
#include <QSqlQuery>
#include <QSqlRecord>
#include <QStandardPaths>
#include <QSslCertificate>
#include <QSslConfiguration>
#include <QSslError>
#include <QUuid>
#include <QUrl>
#include <QVariantMap>

namespace {
class SettingsCookieJar : public QNetworkCookieJar {
public:
    explicit SettingsCookieJar(QSettings &settings) : settings_(settings) {
        QList<QNetworkCookie> cookies;
        for (const QByteArray &line : settings_.value("httpCookies").toByteArray().split('\n')) {
            for (const QNetworkCookie &cookie : QNetworkCookie::parseCookies(line)) {
                if (!cookie.isSessionCookie() && cookie.expirationDate() > QDateTime::currentDateTimeUtc())
                    cookies.append(cookie);
            }
        }
        setAllCookies(cookies);
    }

    bool setCookiesFromUrl(const QList<QNetworkCookie> &cookies, const QUrl &url) override {
        const bool changed = QNetworkCookieJar::setCookiesFromUrl(cookies, url);
        if (changed) {
            QByteArray saved;
            for (const QNetworkCookie &cookie : allCookies()) {
                if (!cookie.isSessionCookie()) saved += cookie.toRawForm() + '\n';
            }
            settings_.setValue("httpCookies", saved);
        }
        return changed;
    }

    void clear() {
        setAllCookies(QList<QNetworkCookie>());
        settings_.remove("httpCookies");
    }

private:
    QSettings &settings_;
};

QString httpMessage(int code, const QByteArray &bytes) {
    const QString detail = QJsonDocument::fromJson(bytes).object().value("detail").toString();
    return QString("HTTP %1").arg(code) + (detail.isEmpty() ? QString() : " — " + detail);
}

QString certificateFingerprint(const QSslCertificate &cert) {
    return QString::fromLatin1(cert.digest(QCryptographicHash::Sha256).toHex()).toUpper();
}
}

TaskBackend::TaskBackend(QObject *parent): QObject(parent), settings_(QStringLiteral("ru.mai"), QStringLiteral("lab2tasks"))
{
    network_.setCookieJar(new SettingsCookieJar(settings_));
    serverUrl_   = settings_.value("url").toString();
    fingerprint_ = settings_.value("fingerprint").toString();
    username_    = settings_.value("username").toString();
    token_       = settings_.value("token").toString();
    offline_     = settings_.value("offline", false).toBool();
    dbReady_     = initDb();

    connect(&periodicSync_, &QTimer::timeout, this, [this]() {
        if (!offline_ && !busy_ && authenticated() && !syncRetry_.isActive()) sync();
    });
    periodicSync_.start(25000);
    syncRetry_.setSingleShot(true);
    connect(&syncRetry_, &QTimer::timeout, this, &TaskBackend::sync);

    pushRetry_.setSingleShot(true);
    pushHandshakeTimeout_.setSingleShot(true);
    connect(&pushRetry_, &QTimer::timeout, this, [this]() { openPushChannel(); });
    connect(&pushHandshakeTimeout_, &QTimer::timeout, this, [this]() {
        pushSocket_.abort();
        schedulePushReconnect();
    });
    connect(&pushSocket_, &QWebSocket::connected, this, [this]() {
        const QSslCertificate cert = pushSocket_.sslConfiguration().peerCertificate();
        const bool pinMatches = cert.isNull() ? pushPinVerified_ : certificateFingerprint(cert) == fingerprint_;
        if (!pinMatches) {
            setServerAvailable(false);
            setMessage("Отпечаток сертификата WebSocket не совпал");
            pushSocket_.abort();
            schedulePushReconnect();
            return;
        }
        const QJsonObject auth{{"type", "authenticate"}, {"token", token_}};
        pushSocket_.sendTextMessage(QString::fromUtf8(QJsonDocument(auth).toJson(QJsonDocument::Compact)));
    });
    connect(&pushSocket_, &QWebSocket::disconnected, this, [this]() {
        pushHandshakeTimeout_.stop();
        pushHeartbeat_.stop();
        setPushConnected(false);
        schedulePushReconnect();
    });
    connect(&pushSocket_, static_cast<void (QWebSocket::*)(QAbstractSocket::SocketError)>(&QWebSocket::error),
            this, [this](QAbstractSocket::SocketError) { schedulePushReconnect(); });
    connect(&pushHeartbeat_, &QTimer::timeout, this, [this]() {
        if (pushAwaitingPong_) {
            pushSocket_.abort();
            return;
        }
        pushAwaitingPong_ = true;
        pushSocket_.ping();
    });
    connect(&pushSocket_, &QWebSocket::pong, this, [this]() { pushAwaitingPong_ = false; });
    connect(&pushSocket_, &QWebSocket::textMessageReceived, this, [this](const QString &message) {
        const QJsonObject event = QJsonDocument::fromJson(message.toUtf8()).object();
        const QString type = event.value("type").toString();
        if (type == "ready") {
            pushRetry_.stop();
            pushHandshakeTimeout_.stop();
            pushRetrySeconds_ = 1;
            pushAwaitingPong_ = false;
            pushHeartbeat_.start(15000);
            setPushConnected(true);
            setServerAvailable(true);
        } else if (type == "tasks_changed") {
            const QString release = event.value("release").toString();
            pushMessage_ = release.isEmpty() ? QStringLiteral("Push: список задач изменён")
                                            : QStringLiteral("Push от сервера %1: список задач изменён").arg(release);
            emit pushMessageChanged();
        } else {
            return;
        }
        if (busy_) pushSyncPending_ = true;
        else sync();
    });
    connect(&pushSocket_, &QWebSocket::sslErrors, this, [this](const QList<QSslError> &errors) {
        QSslCertificate cert = pushSocket_.sslConfiguration().peerCertificate();
        for (const QSslError &error : errors) {
            if (error.error() != QSslError::SelfSignedCertificate &&
                error.error() != QSslError::CertificateUntrusted &&
                error.error() != QSslError::UnableToGetLocalIssuerCertificate) return;
            // Aurora's Qt can supply the leaf here before updating sslConfiguration().
            if (error.error() == QSslError::SelfSignedCertificate) cert = error.certificate();
        }
        if (cert.isNull() || certificateFingerprint(cert) != fingerprint_) {
            setServerAvailable(false);
            setMessage("Отпечаток сертификата WebSocket не совпал");
            pushSocket_.abort();
            return;
        }
        pushPinVerified_ = true;
        pushSocket_.ignoreSslErrors(errors);
    });

    if (!offline_ && authenticated()) {
        openPushChannel();
        QTimer::singleShot(0, this, [this]() { sync(); });
    }
}

TaskBackend::~TaskBackend() {
    // Closing a connected QWebSocket can emit disconnected while it is being destroyed.
    disconnect(&pushSocket_, nullptr, this, nullptr);
    pushSocket_.abort();
    if (db_.isValid()) {
        db_.close();
        db_ = QSqlDatabase();
        QSqlDatabase::removeDatabase("taskCache");
    }
}

bool TaskBackend::initDb() {
    const QString base = QStandardPaths::writableLocation(QStandardPaths::AppDataLocation);
    if (base.isEmpty() || !QDir().mkpath(base)) {
        setMessage("Не удалось создать каталог приложения");
        return false;
    }

    db_ = QSqlDatabase::addDatabase("QSQLITE", "taskCache");
    db_.setDatabaseName(base + "/tasks.sqlite3");
    if (!db_.open()) {
        setMessage("SQLite: " + db_.lastError().text());
        return false;
    }

    QSqlQuery q(db_);
    if (!q.exec(
            "CREATE TABLE IF NOT EXISTS tasks ("
            "local_id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT NOT NULL, account TEXT NOT NULL,"
            "remote_id INTEGER, client_uid TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,"
            "status TEXT NOT NULL, due_date TEXT, dirty TEXT NOT NULL DEFAULT 'none',"
            "deleted INTEGER NOT NULL DEFAULT 0, create_sent INTEGER NOT NULL DEFAULT 0,"
            "UNIQUE(origin,account,client_uid), UNIQUE(origin,account,remote_id))")) {
        setMessage("SQLite: " + q.lastError().text());
        return false;
    }

    // Existing queued creates might have reached the server before an upgrade.
    if (db_.record("tasks").indexOf("create_sent") < 0 &&
        !q.exec("ALTER TABLE tasks ADD COLUMN create_sent INTEGER NOT NULL DEFAULT 1")) {
        setMessage("SQLite: " + q.lastError().text());
        return false;
    }

    return true;
}

void TaskBackend::setMessage(const QString &message) { message_ = message; emit messageChanged(); }
void TaskBackend::setBusy(bool value) {
    if (busy_ == value) return;
    busy_ = value;
    emit busyChanged();
    if (!busy_ && pushSyncPending_ && !syncRetry_.isActive()) {
        QTimer::singleShot(0, this, [this]() {
            if (pushSyncPending_ && !offline_ && authenticated()) sync();
        });
    }
}
void TaskBackend::notifyTasks() { emit tasksChanged(); }
void TaskBackend::setServerAvailable(bool value) {
    if (!value && !serverDetails_.isEmpty()) {
        serverDetails_.clear();
        emit serverDetailsChanged();
    }
    if (serverAvailable_ == value) return;
    serverAvailable_ = value;
    emit serverAvailableChanged();
}
void TaskBackend::setPushConnected(bool value) {
    if (pushConnected_ == value) return;
    pushConnected_ = value;
    emit pushConnectedChanged();
}

void TaskBackend::openPushChannel() {
    if (offline_ || !authenticated() || serverUrl_.isEmpty() || fingerprint_.isEmpty() || pushSocket_.state() != QAbstractSocket::UnconnectedState) return;

    QUrl url(serverUrl_ + "/ws/notifications");
    url.setScheme("wss");
    pushPinVerified_ = false;
    pushSocket_.setSslConfiguration(QSslConfiguration::defaultConfiguration());
    pushHandshakeTimeout_.start(10000);
    pushSocket_.open(url);
}

void TaskBackend::schedulePushReconnect() {
    if (offline_ || !authenticated() || serverUrl_.isEmpty() || pushRetry_.isActive() || pushConnected_) return;
    const int delay = pushRetrySeconds_;
    pushRetrySeconds_ = qMin(pushRetrySeconds_ * 2, 60);
    pushRetry_.start(delay * 1000);
}

void TaskBackend::closePushChannel() {
    pushHandshakeTimeout_.stop();
    pushHeartbeat_.stop();
    if (pushSocket_.state() != QAbstractSocket::UnconnectedState) pushSocket_.abort();
    setPushConnected(false);
    pushRetry_.stop();
    syncRetry_.stop();
    pushSyncPending_ = false;
    pushRetrySeconds_ = syncRetrySeconds_ = 1;
    setServerAvailable(false);
}

void TaskBackend::scheduleSyncRetry() {
    if (offline_ || !authenticated() || syncRetry_.isActive()) return;
    syncRetry_.start(syncRetrySeconds_ * 1000);
    syncRetrySeconds_ = qMin(syncRetrySeconds_ * 2, 60);
}

void TaskBackend::finishSync(const QString &message) {
    syncRetrySeconds_ = 1;
    setBusy(false);
    setMessage(message);
}

QString TaskBackend::syncKey() const {
    return QStringLiteral("etag/") + QString::fromLatin1(QCryptographicHash::hash((serverUrl_ + "|" + username_).toUtf8(), QCryptographicHash::Sha256).toHex());
}

QVariantList TaskBackend::tasks() const {
    QVariantList list;
    if (!dbReady_ || username_.isEmpty()) return list;
    
    QSqlQuery q(db_);
    q.prepare("SELECT local_id,remote_id,title,description,status,COALESCE(due_date,''),dirty "
              "FROM tasks WHERE origin=? AND account=? AND deleted=0 ORDER BY local_id DESC");
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);
    
    if (!q.exec()) return list;
    
    while (q.next()) {
        QVariantMap task;
        task.insert("localId",     q.value(0));
        task.insert("remoteId",    q.value(1));
        task.insert("title",       q.value(2));
        task.insert("description", q.value(3));
        task.insert("status",      q.value(4));
        task.insert("dueDate",     q.value(5));
        task.insert("dirty",       q.value(6));
        list.append(task);
    }

    return list;
}

int TaskBackend::pendingCount() const {
    if (!dbReady_ || username_.isEmpty()) return 0;
    
    QSqlQuery q(db_);
    q.prepare("SELECT COUNT(*) FROM tasks WHERE origin=? AND account=? AND dirty<>'none'");
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);

    return q.exec() && q.next() ? q.value(0).toInt() : 0;
}

void TaskBackend::configure(const QString &url, const QString &sha256Hex) {
    if (busy_) return;

    const QUrl parsed(url.trimmed(), QUrl::StrictMode);
    const QString fp = QString(sha256Hex).remove(QRegularExpression("[:\\s]")).toUpper();
    const QRegularExpression hex("^[0-9A-F]{64}$");
    
    if (!parsed.isValid() || parsed.scheme() != "https" || parsed.host().isEmpty() ||
        parsed.authority().contains('@') || parsed.hasQuery() || parsed.hasFragment() ||
        (!parsed.path().isEmpty() && parsed.path() != "/") || !hex.match(fp).hasMatch()
       ) 
    {
        setMessage("Укажите HTTPS-адрес сервера и 64 символа отпечатка SHA-256");
        return;
    }

    const QString clean = parsed.adjusted(QUrl::RemovePath).toString();
    if (serverUrl_ != clean || fingerprint_ != fp) {
        closePushChannel();
        if (serverUrl_ != clean) {
            username_.clear();
            settings_.remove("username");
        }

        token_.clear();
        settings_.remove("token");
        network_.clearAccessCache();
        static_cast<SettingsCookieJar *>(network_.cookieJar())->clear();
    }

    serverUrl_ = clean;
    fingerprint_ = fp;
    
    settings_.setValue("url", serverUrl_);
    settings_.setValue("fingerprint", fingerprint_);
    
    emit configChanged();
    emit authChanged();
    
    notifyTasks();
    setMessage(authenticated() ? "Настройки HTTPS сохранены." : "Настройки HTTPS сохранены. Войдите в систему.");
}

void TaskBackend::setOffline(bool value) {
    if (busy_ || offline_ == value) return;
    offline_ = value;
    settings_.setValue("offline", value);
    emit offlineChanged();
    setMessage(value ? "Офлайн: данные из SQLite" : "Сеть включена в приложении");
    if (value) {
        closePushChannel();
    } else if (authenticated()) {
        openPushChannel();
        sync();
    }
}

void TaskBackend::request(const QByteArray &method, const QString &path, const QJsonObject &body,
                          const Callback &done, const QByteArray &ifNoneMatch) {
    QNetworkRequest req(QUrl(serverUrl_ + path));
    req.setRawHeader("Accept", "application/json");
    req.setRawHeader("User-Agent", "AuroraTasksLab3/1.1 QtNetwork");

    if (method == "POST" || method == "PUT")               req.setRawHeader("Content-Type", "application/json; charset=utf-8");
    if (!token_.isEmpty() && path != "/api/v1/auth/login") req.setRawHeader("Authorization", QByteArray("Bearer ") + token_.toUtf8());
    if (!ifNoneMatch.isEmpty())                            req.setRawHeader("If-None-Match", ifNoneMatch);

#if QT_VERSION >= QT_VERSION_CHECK(5, 9, 0)
    req.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
#endif
    QNetworkReply *reply = nullptr;
    if      (method == "GET")    reply = network_.get(req);
    else if (method == "POST")   reply = network_.post(req, QJsonDocument(body).toJson(QJsonDocument::Compact));
    else if (method == "PUT")    reply = network_.put(req,  QJsonDocument(body).toJson(QJsonDocument::Compact));
    else if (method == "DELETE") reply = network_.deleteResource(req);
    
    if (!reply) { done(0, QByteArray(), "Неподдерживаемый метод HTTP", QByteArray()); return; }

    connect(reply, &QNetworkReply::encrypted, reply, [this, reply]() {
        if (certificateFingerprint(reply->sslConfiguration().peerCertificate()) != fingerprint_) {
            reply->setProperty("pinMismatch", true);
            reply->abort();
        }
    });

    connect(reply, &QNetworkReply::sslErrors, reply, [this, reply](const QList<QSslError> &errors) {
        if (certificateFingerprint(reply->sslConfiguration().peerCertificate()) != fingerprint_) {
            reply->setProperty("pinMismatch", true);
            return;
        }
        for (const QSslError &error : errors) {
            if (error.error() != QSslError::SelfSignedCertificate &&
                error.error() != QSslError::CertificateUntrusted &&
                error.error() != QSslError::UnableToGetLocalIssuerCertificate) return;
        }
        reply->ignoreSslErrors(errors);
    });

    QTimer *timeout = new QTimer(reply);
    timeout->setSingleShot(true);
    timeout->start(10000);

    connect(timeout, &QTimer::timeout, reply, [reply]() {
        reply->setProperty("timedOut", true);
        reply->abort();
    });

    connect(reply, &QNetworkReply::finished, reply, [this, reply, done, timeout]() {
        timeout->stop();

        const int code = reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
        const QByteArray bytes = reply->isOpen() ? reply->readAll() : QByteArray();
        
        QString error;
        if      (reply->property("timedOut").toBool())                                             error = "Таймаут HTTPS: 10 секунд";
        else if (reply->property("pinMismatch").toBool())                                          error = "Отпечаток сертификата HTTPS не совпал";
        else if (reply->error() != QNetworkReply::NoError && (code < 400 || reply->error() < 200)) error = reply->errorString();

        setServerAvailable(error.isEmpty() && code >= 200 && code < 500);
        
        done(code, bytes, error, reply->rawHeader("ETag"));
        reply->deleteLater();
    });
}

void TaskBackend::login(const QString &name, const QString &password) {
    if (busy_ || offline_)                              { setMessage("Для входа требуется сеть"); return; }
    if (serverUrl_.isEmpty() || fingerprint_.isEmpty()) { setMessage("Сначала настройте HTTPS");  return; }
    if (name.trimmed().isEmpty() || password.isEmpty()) { setMessage("Введите логин и пароль");   return; }
    
    static_cast<SettingsCookieJar *>(network_.cookieJar())->clear();
    setBusy(true);

    QJsonObject body;
    body["username"] = name.trimmed();
    body["password"] = password;

    request("POST", "/api/v1/auth/login", body, [this, name](int code, const QByteArray &bytes, const QString &error, const QByteArray &) 
        {
            setBusy(false);

            if (!error.isEmpty() || code != 200) {
                setMessage(error.isEmpty() ? httpMessage(code, bytes) : error);
                return;
            }

            const QString newToken = QJsonDocument::fromJson(bytes).object().value("access_token").toString();
            
            if (newToken.isEmpty()) { setMessage("Сервер прислал некорректный JWT"); return; }
            
            closePushChannel();
            token_ = newToken;
            username_ = name.trimmed();
            settings_.setValue("token", token_);
            settings_.setValue("username", username_);

            emit authChanged();
            notifyTasks();
            openPushChannel();
            sync();
        }
);
}

void TaskBackend::logout() {
    if (busy_) return;

    closePushChannel();
    token_.clear();
    username_.clear();
    settings_.remove("token");
    settings_.remove("username");

    static_cast<SettingsCookieJar *>(network_.cookieJar())->clear();
    
    emit authChanged();
    notifyTasks();
    setMessage("Вы вышли. Данные в SQLite доступны после повторного входа.");
}

bool TaskBackend::canEdit() const { return dbReady_ && !username_.isEmpty() && !busy_; }

bool TaskBackend::validateTask(const QString &title, const QString &description,
                               const QString &status, const QString &dueDate) {
    if (!dbReady_)  { setMessage("Кэш SQLite недоступен"); return false; }
    if (!canEdit()) { setMessage("Войдите и дождитесь завершения синхронизации"); return false; }

    if (title.trimmed().isEmpty() || title.toUcs4().size() > 120 || description.toUcs4().size() > 1000) {
        setMessage("Заголовок: 1–120 символов, описание: до 1000");
        return false;
    }

    if (status != "new" && status != "in_progress" && status != "done") {
        setMessage("Некорректный статус");
        return false;
    }

    const QDate parsed = QDate::fromString(dueDate, Qt::ISODate);
    if (!dueDate.isEmpty() && (!parsed.isValid() || parsed.toString(Qt::ISODate) != dueDate)) {
        setMessage("Срок должен быть в формате YYYY-MM-DD");
        return false;
    }

    return true;
}

bool TaskBackend::createTask(const QString &title, const QString &description,
                             const QString &status, const QString &dueDate) {
    const QString due = dueDate.trimmed();
    if (!validateTask(title, description, status, due)) return false;
    
    QSqlQuery q(db_);
    q.prepare("INSERT INTO tasks(origin,account,client_uid,title,description,status,due_date,dirty,create_sent) "
              "VALUES(?,?,?,?,?,?,?,'create',0)");
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);
    q.addBindValue(QUuid::createUuid().toString().mid(1, 36));
    q.addBindValue(title.trimmed());
    q.addBindValue(description.isEmpty() ? QStringLiteral("") : description);
    q.addBindValue(status);
    q.addBindValue(due.isEmpty() ? QVariant(QVariant::String) : QVariant(due));

    if (!q.exec()) { setMessage("SQLite: " + q.lastError().text()); return false; }
    
    notifyTasks();
    setMessage("Задача сохранена в SQLite");
    
    if (!offline_ && authenticated()) sync();
    return true;
}

bool TaskBackend::updateTask(int localId, const QString &title, const QString &description,
                             const QString &status, const QString &dueDate) {
    const QString due = dueDate.trimmed();
    if (!validateTask(title, description, status, due)) return false;
    
    QSqlQuery q(db_);
    q.prepare("UPDATE tasks SET title=?,description=?,status=?,due_date=?,"
              "dirty=CASE WHEN remote_id IS NULL THEN 'create' ELSE 'update' END "
              "WHERE local_id=? AND origin=? AND account=? AND deleted=0");
    q.addBindValue(title.trimmed());
    q.addBindValue(description.isEmpty() ? QStringLiteral("") : description);
    q.addBindValue(status);
    q.addBindValue(due.isEmpty() ? QVariant(QVariant::String) : QVariant(due));
    q.addBindValue(localId);
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);

    if (!q.exec())            { setMessage("SQLite: " + q.lastError().text()); return false; }
    if (!q.numRowsAffected()) { setMessage("Задача исчезла из локального списка"); return false; }
    
    notifyTasks();
    setMessage("Изменение сохранено в SQLite");
    
    if (!offline_ && authenticated()) sync();
    return true;
}

void TaskBackend::deleteTask(int localId) {
    if (!canEdit()) return;

    QSqlQuery q(db_);
    q.prepare("DELETE FROM tasks WHERE local_id=? AND origin=? AND account=? AND dirty='create' AND create_sent=0");
    q.addBindValue(localId);
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);
    
    if (!q.exec()) { setMessage("SQLite: " + q.lastError().text()); return; }
    
    if (q.numRowsAffected() == 0) {
        q.prepare("UPDATE tasks SET dirty='delete',deleted=1 WHERE local_id=? AND origin=? AND account=?");
        q.addBindValue(localId);
        q.addBindValue(serverUrl_);
        q.addBindValue(username_);
        if (!q.exec()) { setMessage("SQLite: " + q.lastError().text()); return; }
    }

    notifyTasks();
    setMessage("Удаление сохранено в SQLite");
    if (!offline_ && authenticated()) sync();
}

bool TaskBackend::reportFailure(int code, const QByteArray &bytes, const QString &error,
                                const QString &context) {
    if (error.isEmpty() && code >= 200 && code < 400) return false;
    
    if (code == 401) {
        closePushChannel();
        token_.clear();
        settings_.remove("token");
        static_cast<SettingsCookieJar *>(network_.cookieJar())->clear();
        emit authChanged();
    } else if (!error.isEmpty() || code == 429 || code >= 500) {
        scheduleSyncRetry();
    }

    setBusy(false);
    setMessage((error.isEmpty() ? httpMessage(code, bytes) : error) + ". " + context);
    return true;
}

void TaskBackend::probeError(bool serverError) {
    if (busy_ || offline_ || !authenticated()) return;
    
    setBusy(true);
    request("GET", serverError ? "/api/v1/debug/error" : "/api/v1/tasks/0", QJsonObject(),
            [this](int code, const QByteArray &bytes, const QString &error, const QByteArray &) 
        {
            if (!reportFailure(code, bytes, error, "Запрос проверки завершён.")) {
                setBusy(false);
                setMessage(httpMessage(code, bytes));
            }
        }
    );
}

void TaskBackend::sync() {
    if (offline_)                                       { setMessage("Офлайн: данные и очередь находятся в SQLite"); return; }
    if (busy_)                                          {                                                            return; }
    if (!authenticated())                               { setMessage("Войдите для синхронизации");                   return; }
    if (!dbReady_)                                      { setMessage("Кэш SQLite недоступен");                       return; }
    if (serverUrl_.isEmpty() || fingerprint_.isEmpty()) { setMessage("Сначала настройте HTTPS");                     return; }
    
    syncRetry_.stop();
    pushSyncPending_ = false;
    lastUpload_.clear();
    
    setBusy(true);
    setMessage("Синхронизация задач…");
    request("GET", "/healthz", QJsonObject(), [this](int code, const QByteArray &bytes,
                                                   const QString &error, const QByteArray &) {
        if (reportFailure(code, bytes, error, "Очередь сохранена в SQLite.")) return;
        const QJsonObject health = QJsonDocument::fromJson(bytes).object();
        if (code != 200 || health.value("status").toString() != "ok") {
            setServerAvailable(false);
            reportFailure(code, bytes, "Балансировщик не подтвердил готовность сервера", "Очередь сохранена в SQLite.");
            return;
        }
        const QString details = QStringLiteral("%1 · %2").arg(health.value("instance").toString(),
                                                              health.value("release").toString());
        if (details != serverDetails_) {
            serverDetails_ = details;
            emit serverDetailsChanged();
        }
        syncNext();
    });
}

void TaskBackend::syncNext() {
    QSqlQuery q(db_);
    q.prepare("SELECT local_id,remote_id,client_uid,title,description,status,due_date,dirty "
              "FROM tasks WHERE origin=? AND account=? AND dirty<>'none' ORDER BY local_id LIMIT 1");
    q.addBindValue(serverUrl_);
    q.addBindValue(username_);
    
    if (!q.exec()) { setBusy(false); setMessage("SQLite: " + q.lastError().text()); return; }
    if (!q.next()) { downloadTasks(); return; }

    const int localId = q.value(0).toInt();
    const int remoteId = q.value(1).toInt();
    const QString uid = q.value(2).toString();
    const QString operation = q.value(7).toString();

    QJsonObject body;
    body["title"] = q.value(3).toString();
    body["description"] = q.value(4).toString();
    body["status"] = q.value(5).toString();
    body["due_date"] = q.value(6).isNull() ? QJsonValue(QJsonValue::Null) : QJsonValue(q.value(6).toString());
    
    q.finish();

    QString path = "/api/v1/tasks";
    QByteArray method;
    if (operation == "create" || (operation == "delete" && remoteId == 0)) {
        method = "POST";
        body["client_uid"] = uid;
        q.prepare("UPDATE tasks SET create_sent=1 WHERE local_id=?");
        q.addBindValue(localId);
        if (!q.exec()) { setBusy(false); setMessage("SQLite: " + q.lastError().text()); return; }
    } else {
        method = operation == "delete" ? "DELETE" : "PUT";
        path += "/" + QString::number(remoteId);
    }

    request(method, path, body, [this, localId, uid, operation, method](int code, const QByteArray &bytes,
                                                                      const QString &error, const QByteArray &) {
        const bool missing = code == 404 && (method == "PUT" || method == "DELETE");
        if ((!missing || !error.isEmpty()) && reportFailure(code, bytes, error, "Очередь сохранена в SQLite.")) return;

        QSqlQuery update(db_);
        if      ( method == "DELETE" && (code == 204 || missing))   { update.prepare("DELETE FROM tasks WHERE local_id=?");                                            } 
        else if ( method == "PUT"    && missing)                    { update.prepare("UPDATE tasks SET remote_id=NULL,dirty='create',create_sent=0 WHERE local_id=?"); } 
        else if ((method == "POST"   && (code == 200 || code == 201)) 
              || (method == "PUT"    &&  code == 200)
                ) 
        {
            const QJsonObject task = QJsonDocument::fromJson(bytes).object();
            const int remote = task.value("id").toInt();

            if (remote <= 0 || task.value("client_uid").toString() != uid) {
                setBusy(false);
                setMessage("Некорректный JSON ответа. Очередь сохранена в SQLite.");
                return;
            }

            QString next = "none";

            if (operation == "delete")                next = "delete";
            else if (method == "POST" && code == 200) next = "update";

            update.prepare("UPDATE tasks SET remote_id=?,dirty=?,create_sent=0 WHERE local_id=?");
            update.addBindValue(remote);
            update.addBindValue(next);
        } else {
            setBusy(false);
            setMessage(httpMessage(code, bytes) + ". Неожиданный ответ, очередь сохранена.");
            return;
        }
        update.addBindValue(localId);

        if (!update.exec()) { setBusy(false); setMessage("SQLite: " + update.lastError().text()); return; }

        lastUpload_ = QString::fromLatin1(method) + " " + httpMessage(code, bytes) + " · ";
        notifyTasks();
        syncNext();
    });
}

void TaskBackend::downloadTasks() {
    const QByteArray oldTag = settings_.value(syncKey()).toByteArray();
    request("GET", "/api/v1/tasks", QJsonObject(), [this](int code, const QByteArray &bytes,
                                                        const QString &error, const QByteArray &etag) 
        {

        if (reportFailure(code, bytes, error, "Показаны данные SQLite.")) return;
        
        if (code == 304) {
            finishSync(lastUpload_ + "GET HTTP 304: кэш актуален.");
            return;
        }

        const QJsonDocument doc = QJsonDocument::fromJson(bytes);
        if (code != 200 || !doc.isArray()) {
            setBusy(false);
            setMessage(httpMessage(code, bytes) + ". Ожидался JSON-массив задач.");
            return;
        }

        if (!db_.transaction()) { setBusy(false); setMessage("SQLite: " + db_.lastError().text()); return; }
        
        const QJsonArray items = doc.array();
        QSet<int> seen;
        bool success = true;
        
        for (const QJsonValue &value : items) {
            const QJsonObject item = value.toObject();
            const int id = item.value("id").toInt();
            const QJsonValue due = item.value("due_date");
            
            if (id <= 0 || seen.contains(id)    || item.value("client_uid").toString().isEmpty() 
                || !item.value("title").isString()  || !item.value("description").isString() 
                || !item.value("status").isString() || (!due.isNull() && !due.isString())
               ) 
            {
                success = false;
                break;
            }

            seen.insert(id);
            QSqlQuery find(db_);

            find.prepare("SELECT local_id FROM tasks WHERE origin=? AND account=? AND remote_id=?");
            find.addBindValue(serverUrl_);
            find.addBindValue(username_);
            find.addBindValue(id);

            if (!find.exec()) { success = false; break; }

            const int localId = find.next() ? find.value(0).toInt() : 0;
            find.finish();
            QSqlQuery write(db_);

            if (localId > 0) {
                write.prepare("UPDATE tasks SET client_uid=?,title=?,description=?,status=?,due_date=? WHERE local_id=?");
            } else {
                write.prepare("INSERT INTO tasks(client_uid,title,description,status,due_date,origin,account,remote_id) "
                              "VALUES(?,?,?,?,?,?,?,?)");
            }

            write.addBindValue(item.value("client_uid").toString());
            write.addBindValue(item.value("title").toString());
            write.addBindValue(item.value("description").toString(QStringLiteral("")));
            write.addBindValue(item.value("status").toString());
            write.addBindValue(due.isNull() ? QVariant(QVariant::String) : QVariant(due.toString()));

            if (localId > 0) write.addBindValue(localId);
            else {
                write.addBindValue(serverUrl_);
                write.addBindValue(username_);
                write.addBindValue(id);
            }

            if (!write.exec()) { success = false; break; }
        }
        if (success) {
            QSqlQuery existing(db_);
            existing.prepare("SELECT local_id,remote_id FROM tasks WHERE origin=? AND account=? AND dirty='none'");
            existing.addBindValue(serverUrl_);
            existing.addBindValue(username_);
            success = existing.exec();

            QList<int> removed;
            while (success && existing.next()) {
                if (!seen.contains(existing.value(1).toInt())) removed.append(existing.value(0).toInt());
            }

            existing.finish();
            QSqlQuery remove(db_);
            remove.prepare("DELETE FROM tasks WHERE local_id=?");

            for (int id : removed) {
                remove.bindValue(0, id);
                if (!remove.exec()) { success = false; break; }
            }
        }
        if (!success || !db_.commit()) {
            db_.rollback();
            setBusy(false);
            setMessage("Ошибка обновления SQLite или формата списка. Кэш сохранён.");
            return;
        }

        if (etag.isEmpty()) settings_.remove(syncKey());
        else settings_.setValue(syncKey(), etag);

        notifyTasks();
        finishSync(lastUpload_ + QString("GET HTTP 200: задач синхронизировано — %1.").arg(items.size()));
    }, oldTag);
}
