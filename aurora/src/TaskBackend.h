#pragma once

#include <QObject>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QSettings>
#include <QSqlDatabase>
#include <QVariantList>
#include <QTimer>
#include <QJsonObject>
#include <QWebSocket>
#include <functional>

class TaskBackend : public QObject {
    Q_OBJECT
    Q_PROPERTY(QString serverUrl   READ serverUrl                      NOTIFY configChanged )
    Q_PROPERTY(QString fingerprint READ fingerprint                    NOTIFY configChanged )
    Q_PROPERTY(QString username    READ username                       NOTIFY authChanged   )
    Q_PROPERTY(bool authenticated  READ authenticated                  NOTIFY authChanged   )
    Q_PROPERTY(bool offline        READ offline       WRITE setOffline NOTIFY offlineChanged)
    Q_PROPERTY(bool serverAvailable READ serverAvailable NOTIFY serverAvailableChanged)
    Q_PROPERTY(QString serverDetails READ serverDetails NOTIFY serverDetailsChanged)
    Q_PROPERTY(bool pushConnected READ pushConnected NOTIFY pushConnectedChanged)
    Q_PROPERTY(QString pushMessage READ pushMessage NOTIFY pushMessageChanged)
    Q_PROPERTY(bool busy           READ busy                           NOTIFY busyChanged   )
    Q_PROPERTY(QString message     READ message                        NOTIFY messageChanged)
    Q_PROPERTY(QVariantList tasks  READ tasks                          NOTIFY tasksChanged  )
    Q_PROPERTY(int pendingCount    READ pendingCount                   NOTIFY tasksChanged  )
public:
    explicit TaskBackend(QObject *parent = nullptr);
    ~TaskBackend();

    QString serverUrl()   const { return serverUrl_;        }
    QString fingerprint() const { return fingerprint_;      }
    QString username()    const { return username_;         }
    bool authenticated()  const { return !token_.isEmpty(); }
    bool offline()        const { return offline_;          }
    bool serverAvailable() const { return serverAvailable_; }
    QString serverDetails() const { return serverDetails_; }
    bool pushConnected() const { return pushConnected_;     }
    QString pushMessage() const { return pushMessage_;      }
    bool busy()           const { return busy_;             }
    QString message()     const { return message_;          }
    QVariantList tasks()  const;
    int pendingCount()    const;

    Q_INVOKABLE void configure(const QString &url, const QString &sha256Hex);
    Q_INVOKABLE void login(const QString &name, const QString &password);
    Q_INVOKABLE void logout();
    Q_INVOKABLE void setOffline(bool enabled);
    Q_INVOKABLE void sync();
    Q_INVOKABLE void probeError(bool serverError);
    Q_INVOKABLE bool createTask(const QString &title, const QString &description, const QString &status, const QString &dueDate);
    Q_INVOKABLE bool updateTask(int localId, const QString &title, const QString &description, const QString &status, const QString &dueDate);
    Q_INVOKABLE void deleteTask(int localId);

signals:
    void configChanged();
    void authChanged();
    void offlineChanged();
    void serverAvailableChanged();
    void serverDetailsChanged();
    void pushConnectedChanged();
    void pushMessageChanged();
    void busyChanged();
    void messageChanged();
    void tasksChanged();

private:
    using Callback = std::function<void(int, const QByteArray &, const QString &, const QByteArray &)>;
    void request(const QByteArray &method, const QString &path, const QJsonObject &body, const Callback &done, const QByteArray &ifNoneMatch = QByteArray());
    void setBusy(bool value);
    void setMessage(const QString &message);
    void notifyTasks();
    void syncNext();
    void downloadTasks();
    void openPushChannel();
    void schedulePushReconnect();
    void closePushChannel();
    void scheduleSyncRetry();
    void finishSync(const QString &message);
    void setServerAvailable(bool value);
    void setPushConnected(bool value);
    bool initDb();
    QString syncKey() const;
    bool validateTask(const QString &title, const QString &description, const QString &status, const QString &dueDate);
    bool reportFailure(int code, const QByteArray &bytes, const QString &error, const QString &context);
    bool canEdit() const;

    QSettings settings_;
    QNetworkAccessManager network_;
    QWebSocket pushSocket_;
    QSqlDatabase db_;
    QTimer periodicSync_;
    QTimer syncRetry_;
    QTimer pushRetry_;
    QTimer pushHandshakeTimeout_;
    QTimer pushHeartbeat_;
    QString serverUrl_;
    QString fingerprint_;
    QString username_;
    QString token_;
    QString message_;
    QString pushMessage_;
    QString serverDetails_;
    QString lastUpload_;
    bool dbReady_ = false;
    bool offline_ = false;
    bool serverAvailable_ = false;
    bool pushConnected_ = false;
    bool pushPinVerified_ = false;
    bool pushAwaitingPong_ = false;
    bool pushSyncPending_ = false;
    bool busy_    = false;
    int pushRetrySeconds_ = 1;
    int syncRetrySeconds_ = 1;
};
