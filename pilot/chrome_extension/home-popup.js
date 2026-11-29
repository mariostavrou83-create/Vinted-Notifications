"use strict";

async function pairPrivateHome(origin) {
  if (location.origin !== origin || !document.querySelector("[data-finder-chrome-home]")) {
    return {error: "Open Set up Finder with your Chrome account linked."};
  }
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  const response = await fetch("/api/chrome/home/pair", {
    method: "POST", credentials: "same-origin", redirect: "error", cache: "no-store",
    headers: {"X-CSRF-Token": csrf || ""}
  });
  return response.json();
}

(async () => {
  const panel = document.getElementById("home-controls");
  const status = document.getElementById("home-status");
  const button = document.getElementById("home-action");
  const checkbox = document.getElementById("check-details");
  const option = document.getElementById("detail-option");
  const {origin} = await fetch(chrome.runtime.getURL("finder-site.json")).then(response => response.json());
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  const site = new URL(tab.url);

  function show(label, run) {
    panel.hidden = false;
    document.getElementById("account-link").hidden = true;
    button.textContent = label;
    button.onclick = async () => {
      button.disabled = true;
      try {
        await run();
      } catch {
        status.textContent = "Finder couldn’t complete this action. Reopen the extension and try again.";
      } finally {
        button.disabled = false;
      }
    };
  }

  async function stopWatch() {
    const result = await chrome.runtime.sendMessage({type: "finder-home-stop"});
    if (!result?.ok) throw new Error("Finder could not stop Home alerts.");
    status.textContent = "Home alerts stopped.";
    button.hidden = true;
  }

  if (site.origin === origin && ["/setup", "/"].includes(site.pathname)) {
    const [linked] = await chrome.scripting.executeScript({
      target: {tabId: tab.id}, func: () => Boolean(document.querySelector("[data-finder-chrome-home]"))
    });
    if (!linked.result) return;
    status.textContent = "Use this Chrome for private Home alerts.";
    show("Enable Home alerts", async () => {
      if (!await chrome.permissions.request({origins: [origin + "/*"]})) {
        status.textContent = "Finder needs permission to send your Home matches to this dashboard.";
        return;
      }
      const [pair] = await chrome.scripting.executeScript({
        target: {tabId: tab.id}, func: pairPrivateHome, args: [origin]
      });
      if (!pair.result?.token) {
        status.textContent = pair.result?.error || "Finder couldn’t enable alerts.";
        return;
      }
      await chrome.storage.local.set({nativePairing: {...pair.result, origin}});
      await chrome.tabs.create({url: vintedHome, openerTabId: tab.id});
      window.close();
    });
    return;
  }

  const {connectionDraft} = await chrome.storage.session.get("connectionDraft");
  if (!vintedOrigins.has(site.origin) || !/^\/(?:feed\/?)?$/.test(site.pathname) ||
      connectionDraft?.expires > Date.now()) return;
  const watch = await chrome.runtime.sendMessage({type: "finder-home-state"});
  if (!watch?.paired) return;
  option.hidden = watch.watching;
  if (watch.watching) {
    status.textContent = "Watching @" + watch.username + " · " + watch.accepted + " matches queued. Keep this Home tab visible.";
    show("Stop Home alerts", stopWatch);
    return;
  }
  status.textContent = "Finder will watch the visible Home listings for @" + watch.username + ".";
  show("Watch this Home tab", async () => {
    const checkDetails = checkbox.checked;
    if (checkDetails && !await chrome.permissions.request({origins: [...vintedOrigins].map(url => url + "/*")})) {
      status.textContent = "Allow Vinted access for upload-time checks, or untick the box.";
      return;
    }
    const result = await chrome.runtime.sendMessage({type: "finder-home-start", allowDetails: checkDetails});
    if (!result?.ok) {
      status.textContent = result?.error || "Finder couldn’t start watching this tab.";
      return;
    }
    status.textContent = "Home alerts are on. Keep Vinted Home visible. Finder can send one fresh match from the current view.";
    option.hidden = true;
    show("Stop Home alerts", stopWatch);
  });
})().catch(() => {});
