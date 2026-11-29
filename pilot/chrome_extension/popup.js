"use strict";

const status = document.getElementById("status");
const button = document.getElementById("connect");
const vintedHome = "https://www.vinted.co.uk/";
const vintedOrigins = new Set(["https://www.vinted.co.uk", "https://vinted.co.uk"]);
const instructions = "Open Connect Vinted or Reconnect Vinted from your private Finder chat in desktop Chrome.";

function finderTicket() {
  return document.querySelector("[data-finder-chrome-link]")?.dataset.finderChromeLink || "";
}

async function finishChromeLink(origin, expectedReceipt, username) {
  const setup = document.querySelector("[data-finder-chrome-link]");
  if (location.origin !== origin || location.pathname !== "/connect/from-chat" ||
      setup?.dataset.finderChromeLink !== expectedReceipt) {
    return { error: "Your Finder setup changed. Open a fresh link in your private Finder chat." };
  }
  const response = await fetch("/connect/chrome/finish", {
    method: "POST",
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": setup.dataset.finderCsrf},
    body: JSON.stringify({receipt: expectedReceipt, username})
  });
  return response.json();
}

function offer(label, act) {
  button.textContent = label;
  button.hidden = false;
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await act();
    } catch {
      status.textContent = "Finder could not complete this connection. Refresh the Finder page and try the extension again.";
    } finally {
      button.disabled = false;
    }
  });
}

(async () => {
  const preset = await fetch(chrome.runtime.getURL("finder-site.json")).then(response => response.json());
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  const site = new URL(tab.url);
  if (site.origin === preset.origin && site.pathname === "/connect/from-chat") {
    const [source] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: finderTicket});
    if (!/^[a-f0-9]{64}$/.test(source.result)) {
      status.textContent = instructions;
      return;
    }
    status.textContent = "Sign in on Vinted, then open this extension again on the Vinted tab.";
    offer("Open Vinted", async () => {
      await chrome.storage.session.set({
        connectionDraft: {tabId: tab.id, receipt: source.result, expires: Date.now() + 600_000}
      });
      await chrome.tabs.create({url: vintedHome, openerTabId: tab.id});
      window.close();
    });
    return;
  }

  const {connectionDraft: draft} = await chrome.storage.session.get("connectionDraft");
  if (!vintedOrigins.has(site.origin) || !draft || draft.expires <= Date.now()) {
    status.textContent = instructions;
    return;
  }
  const [visible] = await chrome.scripting.executeScript({
    target: {tabId: tab.id}, func: readOwnProfile, args: [true]
  });
  const username = visible.result;
  if (!username || !visible.documentId) {
    status.textContent = "Sign in and open your own Vinted account menu, then reopen this extension.";
    return;
  }
  status.textContent = "Vinted account in this tab · @" + username;
  offer("Connect account", async () => {
    const [current] = await chrome.scripting.executeScript({
      target: {tabId: tab.id, documentIds: [visible.documentId]}, func: readOwnProfile, args: [true]
    });
    if (current.result !== username) {
      status.textContent = "The account in this tab changed. Reopen the extension on your buying account.";
      button.hidden = true;
      return;
    }
    const [saved] = await chrome.scripting.executeScript({
      target: {tabId: draft.tabId}, func: finishChromeLink, args: [preset.origin, draft.receipt, username]
    });
    if (saved.result.error || saved.result.username !== username) {
      status.textContent = saved.result.error || "Finder did not confirm this account.";
      return;
    }
    await chrome.storage.session.remove("connectionDraft");
    await chrome.tabs.update(draft.tabId, {url: preset.origin + "/setup#vinted", active: true});
    window.close();
  });
})().catch(() => {
  status.textContent = instructions;
});
