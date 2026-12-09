chrome.runtime.sendMessage({ action: "get_status" }, (res) => {
  const el = document.getElementById("status");
  if (!res || !res.ok) {
    el.textContent = "Unable to inspect cookies";
    el.className = "badge warn";
    return;
  }
  if (res.hasNdus) {
    el.textContent = `TeraBox session ready (${res.domain.replace("https://", "")})`;
    el.className = "badge ok";
  } else {
    el.textContent = "Not logged into TeraBox in Chrome yet";
    el.className = "badge warn";
  }
});
