"use strict";

globalThis.finderPrivateHome = true;
const finderSite = fetch(chrome.runtime.getURL("finder-site.json")).then(response => response.json());

async function localState() {
  const {nativePairing: pair} = await chrome.storage.local.get("nativePairing");
  const {origin} = await finderSite;
  return pair?.origin === origin ? pair : null;
}

async function isPaired(pair) {
  return Boolean(pair?.token && (await localState())?.token === pair.token);
}

async function api(origin, path, token, body) {
  const response = await fetch(origin + path, {
    method: "POST",
    credentials: "omit",
    redirect: "error",
    cache: "no-store",
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + token},
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(10000)
  });
  if (!response.ok) throw new Error("Finder did not accept this Home watch.");
  return response.json();
}

importScripts("home-watcher.js");
