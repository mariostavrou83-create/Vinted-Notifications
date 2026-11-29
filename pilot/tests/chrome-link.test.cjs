const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const popup = fs.readFileSync(path.join(__dirname, "../chrome_extension/popup.js"), "utf8");
const finder = "https://finder.example";
const finderTab = {id: 1, url: finder + "/connect/from-chat"};
const vintedTab = {id: 2, url: "https://www.vinted.co.uk/"};
const receipt = "a".repeat(64);

async function openPopup({tab, store, readAccount, pendingUrl = finderTab.url}) {
    const message = {textContent: ""};
    const button = {hidden: true, addEventListener(_event, callback) { this.click = callback; }};
    const events = [];
    const pendingOrigin = new URL(pendingUrl);
    const context = vm.createContext({
        URL,
        Date,
        location: pendingOrigin,
        document: {
            getElementById: id => id === "status" ? message : button,
            querySelector: () => ({dataset: {finderChromeLink: receipt, finderCsrf: "fixture-csrf"}})
        },
        window: {close: () => events.push(["close"])},
        readOwnProfile: () => readAccount(),
        fetch: async (url, options) => {
            if (url === "fixture-preset") return {json: async () => ({origin: finder})};
            events.push(["post", url, options]);
            return {json: async () => ({username: JSON.parse(options.body).username})};
        },
        chrome: {
            runtime: {getURL: () => "fixture-preset"},
            tabs: {
                query: async () => [tab],
                create: async options => events.push(["open", options]),
                update: async (id, options) => events.push(["switch", id, options])
            },
            storage: {session: {
                get: async key => ({[key]: store[key]}),
                set: async values => Object.assign(store, values),
                remove: async key => delete store[key]
            }},
            scripting: {executeScript: async ({target, func, args = []}) => {
                events.push(["inspect", target, func.name]);
                return [{documentId: "visible-document", result: await func(...args)}];
            }}
        }
    });
    await vm.runInContext(popup, context);
    return {events, button, message};
}

test("the Telegram handoff sends the visible buyer name to the original signed-in Finder tab", async () => {
    const store = {};
    const setup = await openPopup({tab: finderTab, store});
    assert.equal(setup.button.textContent, "Open Vinted");
    await setup.button.click();
    assert.equal(setup.events.find(event => event[0] === "open")[1].url, vintedTab.url);

    const vinted = await openPopup({tab: vintedTab, store, readAccount: () => "actual-buyer"});
    assert.match(vinted.message.textContent, /@actual-buyer/);
    await vinted.button.click();
    const [_, url, options] = vinted.events.find(event => event[0] === "post");
    assert.equal(url, "/connect/chrome/finish");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.headers["X-CSRF-Token"], "fixture-csrf");
    assert.deepEqual(JSON.parse(options.body), {receipt, username: "actual-buyer"});
    assert.equal(vinted.events.find(event => event[0] === "switch")[1], finderTab.id);
    assert.equal(store.connectionDraft, undefined);
});

test("an account change or other Finder origin prevents the confirmation request", async () => {
    const store = {connectionDraft: {tabId: 1, receipt, expires: Date.now() + 30_000}};
    const names = ["original", "different"];
    const changed = await openPopup({tab: vintedTab, store, readAccount: () => names.shift()});
    await changed.button.click();
    assert.equal(changed.button.hidden, true);
    assert.equal(changed.events.some(event => event[0] === "post"), false);
    const wrongOrigin = await openPopup({
        tab: vintedTab, store, readAccount: () => "original", pendingUrl: "https://other.example/connect/from-chat"
    });
    await wrongOrigin.button.click();
    assert.match(wrongOrigin.message.textContent, /setup changed/);
    assert.equal(wrongOrigin.events.some(event => event[0] === "post"), false);
});
