// Signed-in user + logout in the header; send the browser to /login when a session expires (HTTP 401).
(function () {
  var nativeFetch = window.fetch.bind(window);
  window.fetch = function () {
    return nativeFetch.apply(null, arguments).then(function (res) {
      if (res.status === 401) { window.location.href = "/login"; }
      return res;
    });
  };
  nativeFetch("/auth/me", { credentials: "same-origin" })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (me) {
      if (!me || !me.auth || !me.email) { return; }
      var box = document.getElementById("auth-user");
      document.getElementById("auth-email").textContent = me.email;
      box.hidden = false;
    })
    .catch(function () {});
})();
