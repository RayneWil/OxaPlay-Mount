const TERABOX_DOMAIN_KEYWORDS = [
  "1024terabox",
  "1024tera",
  "teraboxapp",
  "terabox",
  "4funbox",
  "dubox"
];

let pendingSession = null;
const handledNonces = new Set();

function isTeraBoxDomain(domain) {
  const clean = (domain || "").toLowerCase();
  return TERABOX_DOMAIN_KEYWORDS.some((kw) => clean.includes(kw));
}

async function collectTeraBoxCookies(preferredDomain) {
  const allCookies = await chrome.cookies.getAll({});
  const relevant = allCookies.filter((c) => isTeraBoxDomain(c.domain));
  let prefHost = "";
  try {
    prefHost = new URL(preferredDomain).hostname.replace(/^www\./, "").toLowerCase();
  } catch {
    prefHost = "";
  }

  // Sort so cookies matching the preferred domain come last (winning in kv[c.name] & ndus)
  relevant.sort((a, b) => {
    const aMatch = prefHost && (a.domain || "").toLowerCase().includes(prefHost) ? 1 : 0;
    const bMatch = prefHost && (b.domain || "").toLowerCase().includes(prefHost) ? 1 : 0;
    return aMatch - bMatch;
  });

  const kv = {};
  let ndus = "";
  let bestHost = "";

  for (const c of relevant) {
    if (!c.name || !c.value) continue;
    kv[c.name] = c.value;
    if (c.name === "ndus") {
      ndus = c.value;
      const host = (c.domain || "").replace(/^\./, "");
      if (host) {
        bestHost = host.startsWith("www.") || host.startsWith("dm.") ? `https://${host}` : `https://www.${host}`;
      }
    }
  }

  const header = Object.entries(kv)
    .map(([k, v]) => `${k}=${v}`)
    .join("; ");

  return { header, ndus, domain: bestHost || preferredDomain || "https://www.1024terabox.com" };
}

async function postCookiesToApp(port, nonce, payload) {
  const resp = await fetch(`http://127.0.0.1:${port}/callback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      nonce,
      cookie: payload.header,
      ndus: payload.ndus,
      domain: payload.domain
    })
  });
  return resp.ok;
}

async function handleConnectTab(tabId, urlString) {
  let url;
  try {
    url = new URL(urlString);
  } catch {
    return;
  }

  if (url.hostname !== "127.0.0.1" || url.pathname !== "/connect") {
    return;
  }

  const port = url.port;
  const nonce = url.searchParams.get("nonce") || "";
  const targetDomain = url.searchParams.get("domain") || "https://www.1024terabox.com";
  if (!port || !nonce || handledNonces.has(nonce)) return;
  handledNonces.add(nonce);

  const data = await collectTeraBoxCookies(targetDomain);
  if (data.ndus) {
    const ok = await postCookiesToApp(port, nonce, data);
    if (ok) {
      pendingSession = null;
      try {
        await chrome.tabs.remove(tabId);
      } catch {
        // Tab may already be closed
      }
      return;
    }
  }

  // Not logged in yet: redirect this same tab to TeraBox and watch for ndus
  pendingSession = { port, nonce, tabId, domain: targetDomain };
  await chrome.tabs.update(tabId, { url: `${targetDomain.replace(/\/+$/, "")}/main` });
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  const url = changeInfo.url || tab.url || "";
  if (url && url.startsWith("http://127.0.0.1:") && url.includes("/connect")) {
    handleConnectTab(tabId, url);
  }
});

chrome.cookies.onChanged.addListener(async (changeInfo) => {
  if (!pendingSession || changeInfo.removed) return;
  const c = changeInfo.cookie;
  if (!c || c.name !== "ndus" || !isTeraBoxDomain(c.domain)) return;

  const { port, nonce, tabId, domain } = pendingSession;
  const data = await collectTeraBoxCookies(domain);
  if (!data.ndus) return;

  try {
    const ok = await postCookiesToApp(port, nonce, data);
    if (ok) {
      pendingSession = null;
      try {
        await chrome.tabs.remove(tabId);
      } catch {
        // Ignore
      }
    }
  } catch {
    // Ignore transient errors
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.action === "get_status") {
    collectTeraBoxCookies("https://www.1024terabox.com")
      .then((data) => sendResponse({ ok: true, hasNdus: Boolean(data.ndus), domain: data.domain }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }
});
