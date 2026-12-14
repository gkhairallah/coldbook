// Passkeys (WebAuthn) for the login lock. Converts the server's JSON options to the browser's
// binary form and back. Works at http://localhost (a secure context), not at 127.0.0.1, and at
// this computer's Tailscale name over HTTPS (phone access). Each passkey belongs to the address it was added on.
(function () {
  const toBuf = (s) => {
    const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4));
    return Uint8Array.from(b, (c) => c.charCodeAt(0)).buffer;
  };
  const toB64 = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  function credJSON(c) {
    const r = c.response;
    const out = { id: c.id, rawId: toB64(c.rawId), type: c.type, clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {},
      authenticatorAttachment: c.authenticatorAttachment || undefined, response: { clientDataJSON: toB64(r.clientDataJSON) } };
    if (r.attestationObject) {
      out.response.attestationObject = toB64(r.attestationObject);
      if (r.getTransports) out.response.transports = r.getTransports();
    } else {
      out.response.authenticatorData = toB64(r.authenticatorData);
      out.response.signature = toB64(r.signature);
      if (r.userHandle) out.response.userHandle = toB64(r.userHandle);
    }
    return out;
  }

  function friendly(e) {
    if (!e) return "Passkey didn't work";
    if (e.name === "NotAllowedError") return "Passkey was cancelled or timed out";
    if (e.name === "InvalidStateError") return "This passkey is already added";
    if (e.name === "SecurityError") return "Passkeys need the app at http://localhost. Open it from the app's Dock icon or Start menu shortcut";
    return e.message || "Passkey didn't work";
  }

  window.CDPasskey = {
    supported: () => !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext
      && (location.hostname === "localhost" || location.protocol === "https:")),
    defaultName() {
      const ua = navigator.userAgent || "";
      if (/iPhone/.test(ua)) return "Face ID on iPhone";
      if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return "Touch ID on iPad";
      if (/Android/.test(ua)) return "Phone screen lock";
      return /Win/i.test(navigator.platform) ? "Windows Hello on this PC" : "Touch ID on this Mac";
    },
    friendly,
    async get(o) {
      const publicKey = { ...o, challenge: toBuf(o.challenge),
        allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: toBuf(c.id) })) };
      return credJSON(await navigator.credentials.get({ publicKey }));
    },
    async create(o) {
      const publicKey = { ...o, challenge: toBuf(o.challenge), user: { ...o.user, id: toBuf(o.user.id) },
        excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: toBuf(c.id) })) };
      return credJSON(await navigator.credentials.create({ publicKey }));
    },
  };
})();
