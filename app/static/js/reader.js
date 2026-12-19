import { apiFetch, showToast } from "./api.js";
import { openNaverLoginModal } from "./vnc_modal.js";

function hexToRgba(hex, alpha) {
  const clean = (hex || "#ffffff").replace("#", "");
  if (clean.length !== 6) return `rgba(255,255,255,${alpha})`;
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function fitBubbleText(textEl, containerEl, scaleMultiplier = 1.0) {
  const maxW = Math.max(12, containerEl.clientWidth - 8);
  const maxH = Math.max(12, containerEl.clientHeight - 6);
  let lo = 7;
  let hi = 24;
  let best = 9;

  while (lo <= hi) {
    const mid = Math.floor((lo + hi) / 2);
    textEl.style.fontSize = `${mid}px`;
    if (textEl.scrollWidth <= maxW && textEl.scrollHeight <= maxH) {
      best = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }

  const finalSize = Math.max(7, Math.round(best * scaleMultiplier));
  textEl.style.fontSize = `${finalSize}px`;
}

function scrollToTop() {
  try {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  } catch {
    window.scrollTo(0, 0);
  }
  document.documentElement.scrollTop = 0;
  document.body.scrollTop = 0;
}

export function renderReaderView(root, { titleId, no, navigate, refreshAuthPill }) {
  let pollHandle = null;
  let resizeObserver = null;
  let cancelled = false;
  let hideAllOverlays = false;
  let barsVisible = true;
  let fontScale = Number(localStorage.getItem("wt_font_scale") || "1.0");
  let opacityBias = Number(localStorage.getItem("wt_opacity_bias") || "1.0");
  let currentEpisode = null;

  // Clear previous chapter's tall DOM immediately so viewport resets cleanly to top
  root.innerHTML = `<div class="reader-shell"></div>`;
  scrollToTop();

  const cleanup = () => {
    cancelled = true;
    if (pollHandle) {
      clearTimeout(pollHandle);
      pollHandle = null;
    }
    if (resizeObserver) {
      resizeObserver.disconnect();
      resizeObserver = null;
    }
    window.removeEventListener("keydown", onKeyDown);
  };

  function refitAllBubbles() {
    const overlays = root.querySelectorAll(".bubble-overlay");
    overlays.forEach((box) => {
      const span = box.querySelector(".bubble-text");
      if (span) fitBubbleText(span, box, fontScale);
    });
  }

  function applyOpacity() {
    const overlays = root.querySelectorAll(".bubble-overlay");
    overlays.forEach((box) => {
      const baseHex = box.dataset.bgColor || "#ffffff";
      const baseAlpha = Number(box.dataset.bgAlpha || "0.95");
      const effectiveAlpha = Math.min(1, Math.max(0.4, baseAlpha * opacityBias));
      box.style.backgroundColor = hexToRgba(baseHex, effectiveAlpha);
    });
  }

  function toggleAllOverlays() {
    hideAllOverlays = !hideAllOverlays;
    const strip = root.querySelector(".reader-strip-container");
    const btn = root.querySelector("#toggle-kr-btn");
    if (strip) strip.classList.toggle("hide-all-overlays", hideAllOverlays);
    if (btn) btn.textContent = hideAllOverlays ? "Show English (T)" : "Show Korean (T)";
  }

  function onKeyDown(e) {
    if (e.target && ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    if (e.key === "t" || e.key === "T") {
      e.preventDefault();
      toggleAllOverlays();
    } else if (e.key === "ArrowLeft" && currentEpisode?.prev_no) {
      navigate(`/read/${titleId}/${currentEpisode.prev_no}`);
    } else if (e.key === "ArrowRight" && currentEpisode?.next_no) {
      navigate(`/read/${titleId}/${currentEpisode.next_no}`);
    }
  }

  window.addEventListener("keydown", onKeyDown);

  function renderProgress(job) {
    const pct = Math.min(100, Math.max(0, Number(job?.progress_pct || 0)));
    const msg = job?.message || "Preparing episode...";
    root.innerHTML = `
      <div class="reader-shell">
        <div class="reader-topbar">
          <div class="reader-title-group">
            <a href="/series/${titleId}" class="btn btn-secondary btn-sm" data-link>← Episodes</a>
            <span class="reader-ep-title">Episode ${no}</span>
          </div>
          <div class="reader-controls">
            <button id="reader-settings-btn" class="btn btn-secondary btn-sm" type="button">Settings</button>
          </div>
        </div>
        <div class="card reader-progress-box">
          <h2>Translating Episode ${no}</h2>
          <p class="page-subtitle">${msg}</p>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
          <small>${pct}%${job?.total_panels ? ` · Panel ${job.current_panel}/${job.total_panels}` : ""}</small>
        </div>
      </div>
    `;
    root.querySelector("#reader-settings-btn").onclick = () => navigate("/settings");
  }

  function renderError(message) {
    const needsAuth = /login|auth|redirected/i.test(message || "");
    root.innerHTML = `
      <div class="reader-shell">
        <div class="reader-topbar">
          <div class="reader-title-group">
            <a href="/series/${titleId}" class="btn btn-secondary btn-sm" data-link>← Episodes</a>
            <span class="reader-ep-title">Episode ${no}</span>
          </div>
        </div>
        <div class="card reader-progress-box">
          <h2>Could not load Episode ${no}</h2>
          <p class="page-subtitle">${message}</p>
          <div style="display:flex;gap:0.6rem;justify-content:center;margin-top:1.1rem;flex-wrap:wrap;">
            ${needsAuth ? `<button id="err-connect-btn" class="btn btn-primary" type="button">Connect Naver Account</button>` : ""}
            <button id="err-retry-btn" class="btn btn-secondary" type="button">Retry</button>
          </div>
        </div>
      </div>
    `;
    const retryBtn = root.querySelector("#err-retry-btn");
    if (retryBtn) retryBtn.onclick = () => loadEpisode(true);
    const connBtn = root.querySelector("#err-connect-btn");
    if (connBtn) {
      connBtn.onclick = () =>
        openNaverLoginModal({
          onConnected: () => {
            refreshAuthPill();
            loadEpisode(true);
          },
        });
    }
  }

  function renderEpisode(ep) {
    currentEpisode = ep;
    const prevBtnHtml = ep.prev_no
      ? `<a href="/read/${titleId}/${ep.prev_no}" class="btn btn-secondary btn-sm" data-link>← Prev</a>`
      : `<button class="btn btn-secondary btn-sm" disabled>← Prev</button>`;
    const nextBtnHtml = ep.next_no
      ? `<a href="/read/${titleId}/${ep.next_no}" class="btn btn-primary btn-sm" data-link>Next →</a>`
      : `<button class="btn btn-secondary btn-sm" disabled>Next →</button>`;

    let totalKo = 0;
    let totalEn = 0;
    for (const p of ep.panels || []) {
      for (const b of p.bubbles || []) {
        if ((b.text_ko || "").trim()) totalKo += 1;
        if ((b.text_en || "").trim()) totalEn += 1;
      }
    }

    let bannerHtml = "";
    if (ep.needs_api_key) {
      bannerHtml = `
        <div class="reader-banner">
          <span><strong>OCR ready (${totalKo} bubbles detected)</strong> — configure a Gemini or Google Cloud Translate API key in Settings. This episode will translate automatically when you return.</span>
          <a href="/settings" class="btn btn-primary btn-sm" data-link>Open Settings</a>
        </div>
      `;
    } else if (ep.translation_error) {
      bannerHtml = `
        <div class="reader-banner">
          <span><strong>Translation failed:</strong> ${ep.translation_error} Check your API key in Settings, then click Re-translate.</span>
          <div style="display:flex;gap:0.45rem;flex-shrink:0;">
            <a href="/settings" class="btn btn-secondary btn-sm" data-link>Settings</a>
            <button id="banner-retranslate-btn" class="btn btn-primary btn-sm" type="button">Re-translate</button>
          </div>
        </div>
      `;
    } else if (totalKo > 0 && totalEn === 0) {
      bannerHtml = `
        <div class="reader-banner">
          <span><strong>No English bubbles produced</strong> — OCR detected ${totalKo} bubbles, but the translator returned empty text. Try clicking Re-translate or testing your key in Settings.</span>
          <button id="banner-retranslate-btn" class="btn btn-primary btn-sm" type="button">Re-translate</button>
        </div>
      `;
    }

    root.innerHTML = `
      <div class="reader-shell">
        <div id="reader-topbar" class="reader-topbar">
          <div class="reader-title-group">
            <a href="/series/${titleId}" class="btn btn-secondary btn-sm" data-link>← Series</a>
            <span class="reader-ep-title">${ep.subtitle_en || ep.subtitle_ko || `Episode ${no}`}</span>
            <span class="status-tag">${ep.ocr_provider || "ocr"}</span>
          </div>
          <div class="reader-controls">
            <label class="reader-tuning" title="Adjust bubble text size">
              <span>Size</span>
              <input id="font-scale-range" type="range" min="0.8" max="1.35" step="0.05" value="${fontScale}">
            </label>
            <label class="reader-tuning" title="Adjust bubble background opacity">
              <span>Bg</span>
              <input id="opacity-range" type="range" min="0.5" max="1.05" step="0.05" value="${opacityBias}">
            </label>
            <button id="toggle-kr-btn" class="btn btn-secondary btn-sm" type="button">Show Korean (T)</button>
            <button id="retranslate-btn" class="btn btn-secondary btn-sm" type="button" title="Re-translate using current glossary without re-running OCR">Re-translate</button>
            <button id="reocr-vision-btn" class="btn btn-secondary btn-sm" type="button" title="Re-run OCR with Google Cloud Vision for difficult fonts">Re-OCR Vision</button>
            ${prevBtnHtml}
            ${nextBtnHtml}
          </div>
        </div>

        ${bannerHtml}

        <div id="reader-strip" class="reader-strip-container"></div>

        <div class="reader-bottom-nav">
          ${prevBtnHtml}
          <a href="/series/${titleId}" class="btn btn-secondary btn-sm" data-link>Episode List</a>
          ${nextBtnHtml}
        </div>
      </div>
    `;

    const stripEl = root.querySelector("#reader-strip");
    const topbarEl = root.querySelector("#reader-topbar");

    for (const panel of ep.panels || []) {
      const wrap = document.createElement("div");
      wrap.className = "panel-wrapper";

      const img = document.createElement("img");
      img.className = "panel-img";
      img.loading = panel.index < 3 ? "eager" : "lazy";
      if (panel.width && panel.height) {
        img.width = panel.width;
        img.height = panel.height;
      }
      img.alt = `Panel ${panel.index + 1}`;
      img.src = `/api/episodes/${titleId}/${no}/panels/${panel.filename}`;
      wrap.appendChild(img);

      for (const b of panel.bubbles || []) {
        const displayText = (b.text_en || "").trim();
        if (!displayText) continue;

        const overlay = document.createElement("div");
        overlay.className = "bubble-overlay";
        overlay.style.left = `${b.x_pct}%`;
        overlay.style.top = `${b.y_pct}%`;
        overlay.style.width = `${b.w_pct}%`;
        overlay.style.height = `${b.h_pct}%`;
        overlay.style.color = b.text_color || "#141416";
        overlay.dataset.bgColor = b.bg_color || "#ffffff";
        overlay.dataset.bgAlpha = String(b.bg_alpha ?? 0.95);
        overlay.title = b.text_ko ? `Original: ${b.text_ko} (click to peek)` : "";

        const span = document.createElement("span");
        span.className = "bubble-text";
        span.textContent = displayText;
        overlay.appendChild(span);

        overlay.addEventListener("click", (ev) => {
          ev.stopPropagation();
          overlay.classList.toggle("peek-original");
        });

        wrap.appendChild(overlay);
      }

      wrap.addEventListener("click", () => {
        barsVisible = !barsVisible;
        topbarEl.classList.toggle("bars-hidden", !barsVisible);
      });

      stripEl.appendChild(wrap);
    }

    applyOpacity();
    scrollToTop();
    requestAnimationFrame(() => {
      if (!cancelled) {
        scrollToTop();
        refitAllBubbles();
      }
    });

    resizeObserver = new ResizeObserver(() => refitAllBubbles());
    resizeObserver.observe(stripEl);

    root.querySelector("#toggle-kr-btn").onclick = toggleAllOverlays;

    root.querySelector("#font-scale-range").addEventListener("input", (e) => {
      fontScale = Number(e.target.value);
      localStorage.setItem("wt_font_scale", String(fontScale));
      refitAllBubbles();
    });

    root.querySelector("#opacity-range").addEventListener("input", (e) => {
      opacityBias = Number(e.target.value);
      localStorage.setItem("wt_opacity_bias", String(opacityBias));
      applyOpacity();
    });

    const triggerRetranslate = async () => {
      try {
        await apiFetch(`/api/episodes/${titleId}/${no}/reprocess`, {
          method: "POST",
          body: { translate_only: true },
        });
        showToast("Re-translating bubbles with current glossary...", "info");
        loadEpisode(false, true);
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    root.querySelector("#retranslate-btn").onclick = triggerRetranslate;
    const bannerRetranslate = root.querySelector("#banner-retranslate-btn");
    if (bannerRetranslate) bannerRetranslate.onclick = triggerRetranslate;

    root.querySelector("#reocr-vision-btn").onclick = async () => {
      try {
        await apiFetch(`/api/episodes/${titleId}/${no}/reprocess`, {
          method: "POST",
          body: { ocr_provider: "google_vision", translate_only: false },
        });
        showToast("Queued full re-OCR with Google Cloud Vision...", "info");
        loadEpisode(false, true);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  }

  async function loadEpisode(retry = false, forcePoll = false) {
    try {
      const qs = retry ? "?retry=1" : "";
      const res = await apiFetch(`/api/episodes/${titleId}/${no}${qs}`);
      if (cancelled) return;
      if (res.status === "ready" && res.episode && !forcePoll) {
        renderEpisode(res.episode);
        return;
      }
      if (res.status === "ready" && forcePoll) {
        pollHandle = setTimeout(() => {
          if (!cancelled) loadEpisode(false, false);
        }, 300);
        return;
      }
      if (res.status === "error") {
        renderError(res.job?.error || "Translation worker reported an error.");
        return;
      }
      renderProgress(res.job);
      pollHandle = setTimeout(() => {
        if (!cancelled) loadEpisode(false, false);
      }, 900);
    } catch (err) {
      if (cancelled) return;
      renderError(err.message);
    }
  }

  loadEpisode(false, false);
  return cleanup;
}
