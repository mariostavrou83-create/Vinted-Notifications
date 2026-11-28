"use strict";
(async () => {
  const app = window.Telegram?.WebApp;
  const status = document.getElementById("reconnect-status");
  if (!app?.initData) {
    status.textContent = "Open your private Finder chat, send /reconnect and tap Reconnect Vinted. You can also sign in again from Finder below.";
    return;
  }
  app.ready();
  try {
    const response = await fetch("/connect/telegram/start", {
      method: "POST", credentials: "omit", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({init_data: app.initData})
    });
    const result = await response.json();
    if (!response.ok) { status.textContent = result.error; return; }
    const link = document.getElementById("vinted-sign-in");
    link.href = result.authorization_url;
    link.addEventListener("click", event => {
      try { app.openLink(link.href); event.preventDefault(); }
      catch { /* The link also works in clients that open it directly. */ }
    });
    status.textContent = "Tap Sign in to Vinted and use @" + result.username + ". When Finder says Vinted reconnected, you can close the page.";
    link.hidden = false;
  } catch { status.textContent = "Finder couldn’t open sign-in. Send /reconnect in your private chat for a fresh link."; }
})();
