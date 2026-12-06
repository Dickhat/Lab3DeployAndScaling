(function () {
  "use strict";

  var http = window.TasksHttp;
  var token = document.getElementById("docs-token");
  var authStatus = document.getElementById("docs-auth");
  var forms = document.getElementsByTagName("form");

  function renderAuth() {
    token.value = http.getToken();
    authStatus.textContent = token.value ? "JWT сохранён для запросов." : "JWT отсутствует.";
  }

  function prepare(form) {
    var button = form.getElementsByTagName("button")[0];
    var output = form.getElementsByTagName("pre")[0];
    var method = form.getAttribute("data-method");
    var template = form.getAttribute("data-path");
    var authorize = form.getAttribute("data-auth") === "yes";

    button.disabled = false;
    form.onsubmit = function () {
      var path = template;
      var query = [];
      var headers = {};
      var body = form.elements.namedItem("json");

      output.removeAttribute("hidden");
      for (var i = 0; i < form.elements.length; i++) {
        var field = form.elements[i];
        var value = field.value.replace(/^\s+|\s+$/g, "");
        var kind = field.getAttribute("data-in");

        if (kind === "path") {
          if (!/^\d+$/.test(value)) {
            output.textContent = "Укажите числовой ID задачи.";
            return false;
          }
          
          path = path.replace("{" + field.name + "}", encodeURIComponent(value));
        } else if (value && kind === "query") {
          query.push(encodeURIComponent(field.name) + "=" + encodeURIComponent(value));
        } else if (value && kind === "header") {
          headers[field.name] = value;
        }
      }
      
      if (query.length) path += "?" + query.join("&");
      
      http.setToken(token.value.replace(/^\s+|\s+$/g, ""));
      renderAuth();
      button.disabled = true;
      output.textContent = "Выполняется " + method + " " + path + "…";
      
      http.request(method, path, body ? body.value : null, authorize, headers, function (error, response) {
        button.disabled = false;
        
        if (error) { output.textContent = error; return; }
        
        if (!authorize && response.status === 200 && response.data && response.data.access_token) {
          http.setToken(response.data.access_token);
          renderAuth();
        }
        
        var lines = [method + " " + path, "HTTP " + response.status];
        var names = ["Content-Type", "Location", "ETag", "Last-Modified", "Cache-Control", "WWW-Authenticate"];
        
        for (var i = 0; i < names.length; i++) {
          var value = response.header(names[i]);
          if (value) lines.push(names[i] + ": " + value);
        }
        
        var text = response.data === null ? response.text : JSON.stringify(response.data, null, 2);
        
        if (text) lines.push("", text);
        
        output.textContent = lines.join("\n");
      });
      return false;
    };
  }

  if (!window.XMLHttpRequest || !window.JSON) {
    authStatus.textContent = "Для запросов браузеру нужна поддержка XMLHttpRequest и JSON.";
    return;
  }

  document.getElementById("docs-logout").onclick = function () {
    http.setToken("");
    renderAuth();
  };

  for (var i = 0; i < forms.length; i++) prepare(forms[i]);
  
  renderAuth();
}());
