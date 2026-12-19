import { apiFetch, showToast } from "./api.js";

let rfbInstance = null;
let pollTimer = null;
let countdownTimer = null;

function closeModalUI() {
  const modal = document.getElementById("vnc-modal");
  const viewport = document.getElementById("vnc-viewport");
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (countdownTimer) {
    clearInterval(countdownTimer);
    countdownTimer = null;
  }
  if (rfbInstance) {
    try {
      rfbInstance.disconnect();
    } catch {
      // ignore disconnect errors
    }
    rfbInstance = null;
  }
  if (viewport) viewport.innerHTML = "";
  if (modal) modal.classList.add("hidden");
}

export async function openNaverLoginModal({ onConnected } = {}) {
  const modal = document.getElementById("vnc-modal");
  const viewport = document.getElementById("vnc-viewport");
  const statusText = document.getElementById("vnc-status-text");
  const timerEl = document.getElementById("vnc-timer");
  const cancelBtn = document.getElementById("vnc-cancel-btn");

  modal.classList.remove("hidden");
  viewport.innerHTML = "";
  statusText.textContent = "Launching temporary Chromium session on server...";
  timerEl.textContent = "";

  const handleCancel = async () => {
    cancelBtn.disabled = true;
    try {
      await apiFetch("/api/auth/login-session/cancel", { method: "POST" });
    } catch {
      // ignore cancel errors
    } finally {
      cancelBtn.disabled = false;
      closeModalUI();
    }
  };

  cancelBtn.onclick = handleCancel;

  let session;
  try {
    session = await apiFetch("/api/auth/login-session/start", { method: "POST" });
  } catch (err) {
    statusText.textContent = `Could not start login browser: ${err.message}`;
    showToast(err.message, "error");
    return;
  }

  let remaining = Number(session.expires_in || 180);
  const updateClock = () => {
    const mins = Math.floor(remaining / 60);
    const secs = String(remaining % 60).padStart(2, "0");
    timerEl.textContent = `${mins}:${secs} remaining`;
  };
  updateClock();
  countdownTimer = setInterval(() => {
    remaining = Math.max(0, remaining - 1);
    updateClock();
  }, 1000);

  try {
    const { default: RFB } = await import("/novnc/core/rfb.js");
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}${session.ws_path}`;
    rfbInstance = new RFB(viewport, wsUrl, { shared: true });
    rfbInstance.scaleViewport = true;
    rfbInstance.resizeSession = false;
    rfbInstance.background = "#0d0d0f";

    rfbInstance.addEventListener("connect", () => {
      statusText.textContent = "Connected! Sign in to Naver (or scan QR code) — cookies capture automatically.";
    });

    rfbInstance.addEventListener("disconnect", (e) => {
      if (e?.detail?.clean === false) {
        statusText.textContent = "VNC stream disconnected.";
      }
    });
  } catch (err) {
    statusText.textContent = `noVNC module failed to load: ${err.message}. Use manual cookies in Settings if needed.`;
    showToast("Embedded VNC viewer unavailable in this environment.", "error");
  }

  pollTimer = setInterval(async () => {
    try {
      const st = await apiFetch("/api/auth/login-session/status");
      if (st.status === "completed" || st.connected) {
        closeModalUI();
        showToast("Naver account connected! Session cookies encrypted on server.", "success");
        if (typeof onConnected === "function") {
          onConnected();
        }
      } else if (st.status === "error") {
        statusText.textContent = st.error || "Login session failed.";
        clearInterval(pollTimer);
        pollTimer = null;
      } else if (st.status === "cancelled") {
        closeModalUI();
      }
    } catch {
      // transient poll error
    }
  }, 1200);
}
