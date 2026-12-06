(function () {
  "use strict";

  var token = readSetting("tasksToken");

  function readSetting(key) {
    try { return window.sessionStorage.getItem(key) || ""; }
    catch (error) { return ""; }
  }

  function saveSetting(key, value) {
    try {
      if (value) window.sessionStorage.setItem(key, value);
      else       window.sessionStorage.removeItem(key);
    } catch (error) { /* continue with the in-memory token */ }
  }

  function setToken(value) {
    token = value;
    saveSetting("tasksToken", value);
  }

  function request(method, path, body, authorize, headers, done) {
    var xhr = new XMLHttpRequest();
    var finished = false;
    var timer;

    function finish(error, response) {
      if (finished) return;
      finished = true;
      window.clearTimeout(timer);
      xhr.onreadystatechange = null;
      done(error, response);
    }

    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;

      var status = xhr.status === 1223 ? 204 : xhr.status;
      
      if (!status) {
        finish("Нет ответа. Проверьте сеть и сертификат HTTPS.");
        return;
      }

      var data = null;
      try { if (xhr.responseText) data = JSON.parse(xhr.responseText); }
      catch (error) { /* keep the original response text */ }
      
      finish(null, {
        status: status,
        data: data,
        text: xhr.responseText,
        header: function (name) { return xhr.getResponseHeader(name) || ""; }
      });
    };

    try {
      xhr.open(method, path, true);
      xhr.setRequestHeader("Accept", "application/json");
      
      if (body !== null)      xhr.setRequestHeader("Content-Type", "application/json");
      if (authorize && token) xhr.setRequestHeader("Authorization", "Bearer " + token);
      
      for (var name in headers) {
        if (Object.prototype.hasOwnProperty.call(headers, name)) xhr.setRequestHeader(name, headers[name]);
      }

      timer = window.setTimeout(function () {finish("Таймаут HTTPS (10 секунд)."); xhr.abort();}, 10000);
      xhr.send(body);
    } catch (error) {
      finish("Ошибка запроса: " + error.message);
    }
  }

  window.TasksHttp = {
    request: request,
    getToken: function () { return token; },
    setToken: setToken,
    readSetting: readSetting,
    saveSetting: saveSetting
  };

}());
