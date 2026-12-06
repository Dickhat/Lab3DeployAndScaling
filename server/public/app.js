(function () {
  "use strict";

  var http = window.TasksHttp;
  var editing = null;
  var lastETag = "";
  var apiVersion = http.readSetting("tasksApiVersion") === "v1" ? "v1" : "v2";
  var busy = false;

  function field(id) { return document.getElementById(id); }
  
  function show(message) { field("message").textContent = message; }
  
  function setHidden(id, hidden) {
    if (hidden) field(id).setAttribute("hidden", "hidden");
    else field(id).removeAttribute("hidden");
  }

  function updateAuth() {
    field("authStatus").textContent = http.getToken() ? "Вы вошли." : "Войдите, чтобы работать с задачами.";
  }
  
  function updateVersion() {
    field("apiVersion").value = apiVersion;
    setHidden("filters", apiVersion !== "v2");
    setHidden("summary", apiVersion !== "v2");
    field("versionHint").textContent = apiVersion === "v2"
      ? "/api/v2 — поиск, фильтры, сортировка, PATCH и сводка."
      : "/api/v1 — GET, POST, PUT, DELETE.";
  }

  function setBusy(value) {
    busy = value;
    var buttons = document.getElementsByTagName("button");
    for (var i = 0; i < buttons.length; i++) buttons[i].disabled = value;
    field("apiVersion").disabled = value;
  }

  function resetEditor() {
    editing = null;
    field("taskForm").reset();
    field("editorTitle").textContent = "Новая задача";
    field("save").textContent = "Создать задачу";
    setHidden("cancelEdit", true);
  }

  function clearList() {
    lastETag = "";
    field("summary").textContent = "";
    field("cache").textContent = "ETag пока отсутствует.";
    field("tasks").textContent = http.getToken() ? "Загрузка задач…" : "Войдите для загрузки задач.";
  }

  function api(method, path, body, headers, done) {
    http.request(method, "/api/" + apiVersion + path, body, path !== "/auth/login", headers,
      function (error, response) {
        if (error) { done(error); return; }
        if ((response.status >= 200 && response.status < 300) || response.status === 304) {
          done(null, response);
          return;
        }
        if (response.status === 401 && path !== "/auth/login") {
          http.setToken("");
          updateAuth();
          resetEditor();
          clearList();
        }
        var detail = response.data && response.data.detail;
        done("HTTP " + response.status + (detail ? " — " + detail : ""));
      });
  }

  function finish(message) {
    setBusy(false);
    show(message);
  }

  function listPath() {
    if (apiVersion === "v1") return "/tasks";
    var result = ["sort=" + encodeURIComponent(field("filterSort").value)];
    var query = field("filterQuery").value.trim();
    var status = field("filterStatus").value;
    if (query) result.push("q=" + encodeURIComponent(query));
    if (status) result.push("status=" + encodeURIComponent(status));
    return "/tasks?" + result.join("&");
  }

  function refresh(success) {
    if (!http.getToken()) { finish("Сначала войдите."); return; }
    setBusy(true);
    var headers = lastETag ? { "If-None-Match": lastETag } : {};
    api("GET", listPath(), null, headers, function (error, response) {
      if (error) { finish(error); return; }
      if (response.status === 304) { finish(success || "HTTP 304 — кэш актуален."); return; }
      if (!Array.isArray(response.data)) { finish("Сервер прислал неверный формат списка задач."); return; }
      lastETag = response.header("ETag");
      field("cache").textContent = ["ETag", "Last-Modified", "Cache-Control"].map(function (name) {
        return name + ": " + (response.header(name) || "—");
      }).join(" · ");
      var container = field("tasks");
      container.textContent = response.data.length ? "" : "Пока нет задач.";
      for (var i = 0; i < response.data.length; i++) container.appendChild(taskCard(response.data[i]));
      var message = success || "Задач загружено: " + response.data.length + " (HTTP 200).";
      if (apiVersion !== "v2") { finish(message); return; }
      setBusy(true);
      api("GET", "/tasks/summary", null, {}, function (summaryError, summary) {
        if (summaryError || !summary.data) { finish(summaryError || "Сводка недоступна."); return; }
        var values = summary.data;
        field("summary").textContent = "Всего: " + values.total + " · Новых: " + values["new"] +
          " · В работе: " + values.in_progress + " · Готово: " + values.done + " · Просрочено: " + values.overdue;
        finish(message);
      });
    });
  }

  function mutate(method, path, payload) {
    setBusy(true);
    api(method, path, payload, {}, function (error, response) {
      if (error) { finish(error); return; }
      resetEditor();
      lastETag = "";
      refresh(method + " — HTTP " + response.status + ".");
    });
  }

  function editTask(id) {
    setBusy(true);
    api("GET", "/tasks/" + id, null, {}, function (error, response) {
      if (error || !response.data) { finish(error || "Сервер прислал неверный формат задачи."); return; }
      editing = response.data;
      field("title").value = editing.title;
      field("description").value = editing.description || "";
      field("status").value = editing.status;
      field("dueDate").value = editing.due_date || "";
      field("editorTitle").textContent = "Задача №" + id;
      field("save").textContent = "Сохранить";
      setHidden("cancelEdit", false);
      field("title").focus();
      finish("GET — HTTP " + response.status + ".");
    });
  }

  function append(parent, tag, label, cssClass) {
    var child = document.createElement(tag);
    if (label) child.textContent = label;
    if (cssClass) child.className = cssClass;
    parent.appendChild(child);
    return child;
  }

  function taskCard(task) {
    var card = document.createElement("article");
    var names = { "new": "Новая", in_progress: "В работе", done: "Готово" };
    card.className = "task";
    append(card, "h3", task.title);
    append(card, "p", task.description || "Без описания");
    append(card, "p", "№ " + task.id + " · " + names[task.status] +
      " · Срок: " + (task.due_date || "не указан"), "meta");
    var actions = append(card, "div", "", "actions");
    append(actions, "button", "Редактировать", "secondary").onclick = function () { editTask(task.id); };
    append(actions, "button", "Удалить", "danger").onclick = function () {
      if (window.confirm("Удалить «" + task.title + "»?")) mutate("DELETE", "/tasks/" + task.id, null);
    };
    return card;
  }

  if (!window.XMLHttpRequest || !window.JSON) {
    show("Для запросов браузеру нужна поддержка XMLHttpRequest и JSON.");
    return;
  }

  field("loginForm").onsubmit = function () {
    if (busy) return false;
    setBusy(true);
    
    var body = JSON.stringify({ username: field("login").value.trim(), password: field("password").value });
    
    api("POST", "/auth/login", body, {}, function (error, response) {
      if (error || !response.data || !response.data.access_token) {
        finish(error || "Сервер не вернул токен.");
        return;
      }

      http.setToken(response.data.access_token);
      resetEditor();
      clearList();

      updateAuth();
      refresh();
    });
    return false;
  };

  field("logout").onclick = function () {
    http.setToken("");

    resetEditor();
    clearList();

    updateAuth();
    show("Вы вышли.");
  };

  field("taskForm").onsubmit = function () {
    if (busy || !http.getToken()) { if (!busy) show("Сначала войдите."); return false; }
    
    var payload = {
      title: field("title").value.trim(), description: field("description").value,
      status: field("status").value, due_date: field("dueDate").value.trim() || null
    };

    var path = editing ? "/tasks/" + editing.id : "/tasks";
    var method = editing ? "PUT" : "POST";
    
    if (editing && apiVersion === "v2") {
      method = "PATCH";
      var patch = {};

      Object.keys(payload).forEach(function (name) {
        if (payload[name] !== editing[name]) patch[name] = payload[name];
      });

      if (!Object.keys(patch).length) { show("Нет изменений для PATCH."); return false; }
      
      payload = patch;
    }
    mutate(method, path, JSON.stringify(payload));
    return false;
  };

  field("apiVersion").onchange = function () {
    apiVersion = field("apiVersion").value;
    http.saveSetting("tasksApiVersion", apiVersion);
    
    resetEditor();
    clearList();
    
    updateVersion();
    if (http.getToken()) refresh();
  };

  field("filters").onsubmit = function () {
    if (!busy) { lastETag = ""; refresh(); }
    return false;
  };

  field("cancelEdit").onclick = resetEditor;
  field("reload").onclick = function () { if (!busy) refresh(); };

  updateVersion();
  updateAuth();

  if (http.getToken()) refresh();
}());
