(() => {
  const tg = window.Telegram ? window.Telegram.WebApp : null;
  function syncTelegramTheme() {
    if (tg && (tg.colorScheme === "light" || tg.colorScheme === "dark")) {
      document.documentElement.dataset.theme = tg.colorScheme;
    }
  }
  function haptic(kind) {
    if (!tg || !tg.HapticFeedback) return;
    try {
      if (kind === "select") tg.HapticFeedback.selectionChanged();
      else if (kind === "light") tg.HapticFeedback.impactOccurred("light");
      else if (kind === "success" || kind === "error") tg.HapticFeedback.notificationOccurred(kind);
    } catch (_) {}
  }
  if (tg) {
    tg.ready();
    tg.expand();
    syncTelegramTheme();
    if (typeof tg.onEvent === "function") {
      tg.onEvent("themeChanged", syncTelegramTheme);
    }
  }

  function syncViewportHeight() {
    const h = window.visualViewport ? window.visualViewport.height : window.innerHeight;
    if (h) {
      document.documentElement.style.setProperty("--vp-h", `${Math.round(h)}px`);
    }
  }
  syncViewportHeight();
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", syncViewportHeight);
  }
  window.addEventListener("resize", syncViewportHeight);

  const AVATAR_GRADIENTS = [
    "#243044",
    "#2a2936",
    "#22332c",
    "#352d24",
    "#2c2c30",
    "#21313a",
  ];

  const state = {
    token: "",
    filter: "all",
    activeChat: null,
    replyToMsgId: null,
    selectedFile: null,
    aiDraft: null,
    aiRecommendedForwards: [],
    forwardMode: "into_chat",
    forwardSourceId: null,
    forwardSelectedIds: new Set(),
    forwardOutMsgId: null,
    forwardOutTargetChatId: null,
    analyzeForwards: [],
  };

  const $ = (id) => document.getElementById(id);

  function avatarStyle(seed) {
    const s = String(seed || "A");
    let h = 0;
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return AVATAR_GRADIENTS[h % AVATAR_GRADIENTS.length];
  }

  function avatarLetter(name) {
    const clean = String(name || "؟").trim();
    return clean ? clean[0].toUpperCase() : "؟";
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add("hidden"), 3000);
  }

  function skeletonHtml(count = 4) {
    return Array.from({ length: count }, () => `<div class="skeleton"></div>`).join("");
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.token) {
      headers.set("Authorization", `Bearer ${state.token}`);
    } else if (tg && tg.initData) {
      headers.set("X-Telegram-Init-Data", tg.initData);
    }
    if (!(options.body instanceof FormData) && options.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    const resp = await fetch(path, { ...options, headers });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        detail = j.detail || j.error || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return resp.json();
  }

  function mediaUrl(chatId, msgId, thumb = 0) {
    return `/api/media/${chatId}/${msgId}?thumb=${thumb}&token=${encodeURIComponent(state.token)}`;
  }

  function avatarUrl(chatId) {
    return `/api/avatar/${chatId}?token=${encodeURIComponent(state.token)}`;
  }

  function renderAvatarHtml(chatId, name, extraClass = "") {
    return `<div class="avatar ${extraClass}" style="background:${avatarStyle(name)}"><span>${escapeHtml(avatarLetter(name))}</span><img class="avatar-img" loading="lazy" src="${avatarUrl(chatId)}" onload="this.classList.add('loaded')" onerror="this.remove()" alt="" /></div>`;
  }

  function formatTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleTimeString("fa-IR", { hour: "2-digit", minute: "2-digit" });
    } catch (_) {
      return "";
    }
  }

  async function authenticate() {
    const initData = tg && tg.initData ? tg.initData : "";
    if (!initData) {
      $("auth-error").classList.remove("hidden");
      $("main-views").classList.add("hidden");
      $("bottom-nav").classList.add("hidden");
      return false;
    }
    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ init_data: initData }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Auth failed");
      }
      const data = await res.json();
      state.token = data.token;
      return true;
    } catch (e) {
      $("auth-error").classList.remove("hidden");
      $("auth-error-msg").textContent = `خطای احراز هویت: ${e.message}`;
      $("main-views").classList.add("hidden");
      $("bottom-nav").classList.add("hidden");
      return false;
    }
  }

  async function loadStatus() {
    const st = await api("/api/status");
    const acc = st.account || {};
    const name = acc.first_name || "پشتیبان";
    const uname = acc.username ? `@${acc.username}` : "";
    const modeLabel = st.mode === "auto" ? "خودکار" : "تایید";
    $("header-subtitle").innerHTML = acc.username
      ? `${escapeHtml(name)} <span class="ltr-inline" dir="ltr">@${escapeHtml(acc.username)}</span>`
      : escapeHtml(name);
    $("stat-pending").textContent = String(st.pending_count || 0);
    $("stat-kb").textContent = String(st.stats.total_entries || 0);
    $("stat-mode").textContent = modeLabel;

    const badge = $("nav-draft-badge");
    if (st.pending_count > 0) {
      badge.textContent = st.pending_count;
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }

    $("settings-account").innerHTML = `${escapeHtml(name)} (${
      acc.username ? `<span class="ltr-inline" dir="ltr">@${escapeHtml(acc.username)}</span>` : escapeHtml(acc.id || "-")
    }) — پاسخ‌های ارسالی: ${st.stats.sent_replies_count}`;
    $("btn-mode-approve").classList.toggle("active", st.mode === "approve");
    $("btn-mode-auto").classList.toggle("active", st.mode === "auto");
  }

  let inboxSearchTimer = null;
  let inboxSearchSeq = 0;

  async function loadInbox(opts = {}) {
    const seq = ++inboxSearchSeq;
    const q = $("inbox-search").value.trim();
    const list = $("inbox-list");
    list.innerHTML = skeletonHtml(5);
    try {
      const freshParam = opts.fresh ? "&fresh=1" : "";
      const data = await api(`/api/chats?filter=${encodeURIComponent(state.filter)}&q=${encodeURIComponent(q)}${freshParam}`);
      if (seq !== inboxSearchSeq) return [];
      const unreadTotal = data.chats.filter((c) => c.unread_count > 0).length;
      if (state.filter === "all" && !q) {
        $("stat-unread").textContent = String(unreadTotal);
      }
      if (!data.chats.length) {
        list.innerHTML = `<div class="glass-card muted">${
          q ? "هیچ پیوی‌ای با این عبارت پیدا نشد." : "پیوی‌ای پیدا نشد."
        }</div>`;
        return [];
      }
      list.innerHTML = "";
      for (const c of data.chats) {
        const el = document.createElement("div");
        el.className = "chat-item";
        const mediaTag = c.last_media ? `[${c.last_media}] ` : "";
        el.innerHTML = `
          ${renderAvatarHtml(c.chat_id, c.name)}
          <div class="chat-item-main">
            <div class="chat-item-title">
              <span>${escapeHtml(c.name)}</span>
              ${c.username ? `<span class="muted small-text ltr-inline" dir="ltr">@${escapeHtml(c.username)}</span>` : ""}
            </div>
            <div class="chat-item-preview">${escapeHtml(mediaTag + (c.last_message || "..."))}</div>
          </div>
          ${c.unread_count > 0 ? `<span class="unread-badge">${c.unread_count}</span>` : ""}
        `;
        el.onclick = () => openChat(c);
        list.appendChild(el);
      }
      return data.chats;
    } catch (e) {
      if (seq === inboxSearchSeq) {
        list.innerHTML = `<div class="glass-card muted">خطا: ${escapeHtml(e.message)}</div>`;
      }
      return [];
    }
  }

  async function resolveAndOpen() {
    const target = $("inbox-search").value.trim();
    if (!target) return;
    try {
      const user = await api(`/api/chats/resolve?target=${encodeURIComponent(target)}`);
      openChat(user);
    } catch (e) {
      showToast(e.message);
    }
  }

  async function openChat(chat) {
    state.activeChat = chat;
    state.replyToMsgId = null;
    state.aiDraft = null;
    state.aiRecommendedForwards = [];
    clearAttachment();
    $("reply-strip").classList.add("hidden");
    $("ai-panel").classList.add("hidden");

    const av = $("chat-peer-avatar");
    av.style.background = avatarStyle(chat.name);
    av.innerHTML = `<span>${escapeHtml(avatarLetter(chat.name))}</span><img class="avatar-img" src="${avatarUrl(chat.chat_id)}" onload="this.classList.add('loaded')" onerror="this.remove()" alt="" />`;

    $("chat-peer-name").textContent = chat.name || String(chat.chat_id);
    $("chat-peer-sub").textContent = chat.username ? `@${chat.username}` : `ID: ${chat.chat_id}`;
    $("view-chat").classList.remove("hidden");
    await loadChatMessages();
  }

  async function loadChatMessages() {
    if (!state.activeChat) return;
    const box = $("chat-messages");
    box.innerHTML = skeletonHtml(4);
    try {
      const data = await api(`/api/chats/${state.activeChat.chat_id}/messages?limit=25`);
      box.innerHTML = "";
      for (const m of data.messages) {
        const bubble = document.createElement("div");
        bubble.className = `msg-bubble ${m.is_out ? "msg-out" : "msg-in"}`;

        let fwdHtml = "";
        if (m.is_forwarded) {
          fwdHtml = `<div class="fwd-pill">↪ فروارد شده${m.fwd_source_title ? ` از ${escapeHtml(m.fwd_source_title)}` : ""}</div>`;
        }

        let mediaHtml = "";
        if (m.media_type === "photo") {
          const thumbSrc = mediaUrl(state.activeChat.chat_id, m.id, 1);
          const fullSrc = mediaUrl(state.activeChat.chat_id, m.id, 0);
          mediaHtml = `<img class="msg-media-img" src="${thumbSrc}" onclick="window._openLightbox('${fullSrc}')" alt="" />`;
        } else if (m.media_type === "video") {
          const vSrc = mediaUrl(state.activeChat.chat_id, m.id, 0);
          mediaHtml = `<video class="msg-media-video" controls preload="metadata" src="${vSrc}"></video>`;
        } else if (m.media_type === "voice") {
          const aSrc = mediaUrl(state.activeChat.chat_id, m.id, 0);
          mediaHtml = `<audio class="msg-media-audio" controls preload="metadata" src="${aSrc}"></audio>`;
        } else if (m.media_type === "document") {
          mediaHtml = `<div class="msg-file-chip"><span>📎</span><span class="ltr-inline" dir="ltr">${escapeHtml(m.file_name || "فایل")}</span></div>`;
        }

        const textHtml = m.text ? `<div class="msg-text">${escapeHtml(m.text)}</div>` : "";
        let rxHtml = "";
        if (Array.isArray(m.reactions) && m.reactions.length) {
          rxHtml = `<div class="msg-reactions">${m.reactions
            .map((r) => `<span class="msg-rx-pill${r.chosen ? " chosen" : ""}">${escapeHtml(r.emoji)}${r.count > 1 ? ` <b>${r.count}</b>` : ""}</span>`)
            .join("")}</div>`;
        }
        const likeBtnHtml = m.is_out ? "" : `<button class="msg-act-btn${m.my_reacted ? " reacted" : ""}" data-act="like">❤️</button>`;
        bubble.innerHTML = `${fwdHtml}${mediaHtml}${textHtml}${rxHtml}<div class="msg-meta"><span>${formatTime(m.date)}</span><div class="msg-actions">${likeBtnHtml}<button class="msg-act-btn" data-act="reply">ریپلای</button><button class="msg-act-btn" data-act="fwd">فروارد</button></div></div>`;
        const likeBtn = bubble.querySelector('[data-act="like"]');
        if (likeBtn) {
          likeBtn.onclick = async () => {
            const wasReacted = likeBtn.classList.contains("reacted");
            try {
              await api(`/api/chats/${state.activeChat.chat_id}/react`, {
                method: "POST",
                body: JSON.stringify({ msg_id: m.id, emoticon: wasReacted ? "" : "\u2764" }),
              });
              likeBtn.classList.toggle("reacted", !wasReacted);
              showToast(wasReacted ? "ری‌اکشن برداشته شد" : "❤️ ری‌اکشن ثبت شد");
              await loadMessages(state.activeChat.chat_id);
            } catch (err) {
              showToast(err.message);
            }
          };
        }
        bubble.querySelector('[data-act="reply"]').onclick = () => {
          state.replyToMsgId = m.id;
          $("reply-strip-content").textContent = (m.text || m.file_name || `[${m.media_type}]`).slice(0, 60);
          $("reply-strip").classList.remove("hidden");
        };
        bubble.querySelector('[data-act="fwd"]').onclick = () => openForwardOutModal(m.id);
        box.appendChild(bubble);
      }
      box.scrollTop = box.scrollHeight;
    } catch (e) {
      box.innerHTML = `<div class="muted">خطا در دریافت پیام‌ها: ${escapeHtml(e.message)}</div>`;
    }
  }

  window._openLightbox = (src) => {
    $("lightbox-img").src = src;
    $("modal-lightbox").classList.remove("hidden");
  };

  async function requestAiDraft() {
    if (!state.activeChat) return;
    const btn = $("btn-ai-draft");
    btn.disabled = true;
    try {
      const data = await api(`/api/chats/${state.activeChat.chat_id}/ai-draft`, { method: "POST" });
      const dec = data.decision;
      state.aiDraft = {
        draft_id: data.draft_id,
        question_text: data.question_text,
        category: dec.matched_category,
      };
      state.aiRecommendedForwards = dec.recommended_forwards || [];

      $("ai-badge-cat").textContent = dec.matched_category || "عمومی";
      $("ai-badge-conf").textContent = `${Math.round((dec.confidence || 0) * 100)}%`;
      $("ai-badge-app").textContent = dec.detected_app || "";
      const qPrev = (data.question_text || "").trim();
      if (qPrev) {
        $("ai-question-text").textContent = qPrev;
        $("ai-question-preview").classList.remove("hidden");
      } else {
        $("ai-question-preview").classList.add("hidden");
      }
      $("ai-draft-text").value = dec.draft_reply || "";

      const fwdsWrap = $("ai-forwards-wrap");
      const fwdsList = $("ai-forwards-list");
      if (state.aiRecommendedForwards.length > 0) {
        fwdsList.innerHTML = "";
        state.aiRecommendedForwards.forEach((f, idx) => {
          const row = document.createElement("label");
          row.className = "fwd-chip";
          row.innerHTML = `<input type="checkbox" data-idx="${idx}" checked /><span>${escapeHtml(f.label || f.file_name || "فایل/پیام آموزشی")} <small class="muted">(${escapeHtml(f.source_title || "")})</small></span>`;
          fwdsList.appendChild(row);
        });
        fwdsWrap.classList.remove("hidden");
        $("btn-ai-send").textContent = "ارسال پاسخ + فروارد";
      } else {
        fwdsWrap.classList.add("hidden");
        $("btn-ai-send").textContent = "ارسال پاسخ";
      }

      $("ai-panel").classList.remove("hidden");
    } catch (e) {
      showToast(`خطا: ${e.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  async function sendAiDraftDirectly() {
    if (!state.activeChat) return;
    const text = $("ai-draft-text").value.trim();
    if (!text) return;
    $("btn-ai-send").disabled = true;
    try {
      await api(`/api/chats/${state.activeChat.chat_id}/send-text`, {
        method: "POST",
        body: JSON.stringify({
          text,
          reply_to_msg_id: state.replyToMsgId,
          draft_id: state.aiDraft ? state.aiDraft.draft_id : null,
          learn: $("ai-learn-toggle").checked,
          question_text: state.aiDraft ? state.aiDraft.question_text : "",
          category: state.aiDraft ? state.aiDraft.category : "",
        }),
      });

      const checked = Array.from(document.querySelectorAll("#ai-forwards-list input:checked"))
        .map((cb) => state.aiRecommendedForwards[Number(cb.dataset.idx)])
        .filter(Boolean);

      if (checked.length > 0) {
        const bySource = new Map();
        for (const f of checked) {
          const key = String(f.from_chat_id);
          if (!bySource.has(key)) bySource.set(key, []);
          bySource.get(key).push(Number(f.message_id));
        }
        for (const [fromId, msgIds] of bySource.entries()) {
          await api(`/api/chats/${state.activeChat.chat_id}/forward`, {
            method: "POST",
            body: JSON.stringify({ from_chat_id: fromId, message_ids: msgIds, drop_author: true }),
          });
        }
      }

      $("ai-panel").classList.add("hidden");
      showToast(checked.length ? "✅ پاسخ و فایل‌های پیشنهادی ارسال شدند" : "✅ پاسخ ارسال شد");
      await loadChatMessages();
      loadStatus();
    } catch (e) {
      showToast(`خطا: ${e.message}`);
    } finally {
      $("btn-ai-send").disabled = false;
    }
  }

  // Analyze & Learn from Chat
  async function openAnalyzeModal() {
    if (!state.activeChat) return;
    $("modal-analyze").classList.remove("hidden");
    $("analyze-loading").classList.remove("hidden");
    $("analyze-form").classList.add("hidden");
    $("btn-save-analyze").disabled = true;

    try {
      const data = await api(`/api/chats/${state.activeChat.chat_id}/analyze-chat`, { method: "POST" });
      const a = data.analysis;
      state.analyzeForwards = a.recommended_forwards || [];

      $("analyze-summary-box").textContent = a.analysis_summary || "مکالمه تحلیل شد و آماده ذخیره در دیتابیس است.";
      $("an-category").value = a.category || "";
      $("an-app").value = a.app_name || "";
      $("an-summary").value = a.problem_summary || "";
      $("an-samples").value = a.sample_questions || "";
      $("an-answer").value = a.canonical_answer || "";
      $("an-keywords").value = a.keywords || "";

      const list = $("an-forwards-list");
      list.innerHTML = "";
      if (state.analyzeForwards.length === 0) {
        list.innerHTML = `<div class="muted small-text">فایل یا پیام فرواردی در پاسخ‌های این چت نبود (فقط متن پاسخ ذخیره می‌شود).</div>`;
      } else {
        state.analyzeForwards.forEach((f, idx) => {
          const item = document.createElement("label");
          item.className = "modal-item row-gap";
          item.innerHTML = `
            <input type="checkbox" data-idx="${idx}" checked />
            <div>
              <strong>${escapeHtml(f.label || f.file_name || "فایل/پیام")}</strong>
              <div class="muted small-text">منبع: ${escapeHtml(f.source_title || "")} (${escapeHtml(f.media_type || "")})</div>
            </div>
          `;
          list.appendChild(item);
        });
      }

      $("analyze-loading").classList.add("hidden");
      $("analyze-form").classList.remove("hidden");
      $("btn-save-analyze").disabled = false;
    } catch (e) {
      $("modal-analyze").classList.add("hidden");
      showToast(`خطا در تحلیل چت: ${e.message}`);
    }
  }

  async function saveAnalyzeToKB() {
    const selectedForwards = Array.from(document.querySelectorAll("#an-forwards-list input:checked"))
      .map((cb) => state.analyzeForwards[Number(cb.dataset.idx)])
      .filter(Boolean);

    $("btn-save-analyze").disabled = true;
    try {
      await api("/api/kb/learn", {
        method: "POST",
        body: JSON.stringify({
          question: $("an-summary").value.trim(),
          problem_summary: $("an-summary").value.trim(),
          sample_questions: $("an-samples").value.trim(),
          answer: $("an-answer").value.trim(),
          category: $("an-category").value.trim() || "یادگیری از چت",
          app_name: $("an-app").value.trim(),
          keywords: $("an-keywords").value.trim(),
          recommended_forwards: selectedForwards,
        }),
      });
      $("modal-analyze").classList.add("hidden");
      showToast("✅ الگو و فرواردها در مغز ایجنت ذخیره شدند!");
      loadStatus();
    } catch (e) {
      showToast(`خطا در ذخیره: ${e.message}`);
    } finally {
      $("btn-save-analyze").disabled = false;
    }
  }

  function handleFilePicked(file) {
    if (!file) return;
    state.selectedFile = file;
    $("attach-name").textContent = `${file.name} (${(file.size / (1024 * 1024)).toFixed(1)} MB)`;
    const thumb = $("attach-thumb");
    if (file.type.startsWith("image/")) {
      thumb.src = URL.createObjectURL(file);
      thumb.classList.remove("hidden");
    } else {
      thumb.classList.add("hidden");
    }
    $("attach-strip").classList.remove("hidden");
  }

  function clearAttachment() {
    state.selectedFile = null;
    $("file-photo").value = "";
    $("file-media").value = "";
    $("attach-as-doc").checked = false;
    $("attach-strip").classList.add("hidden");
  }

  async function sendComposer() {
    if (!state.activeChat) return;
    const text = $("composer-input").value.trim();
    const btn = $("btn-send");

    if (state.selectedFile) {
      btn.disabled = true;
      showToast("در حال آپلود و ارسال...");
      try {
        const fd = new FormData();
        fd.append("file", state.selectedFile);
        fd.append("caption", text);
        fd.append("reply_to_msg_id", String(state.replyToMsgId || 0));
        fd.append("send_as_document", String($("attach-as-doc").checked));
        await api(`/api/chats/${state.activeChat.chat_id}/send-media`, { method: "POST", body: fd });
        $("composer-input").value = "";
        clearAttachment();
        state.replyToMsgId = null;
        $("reply-strip").classList.add("hidden");
        showToast("✅ فایل ارسال شد");
        await loadChatMessages();
        loadStatus();
      } catch (e) {
        showToast(`خطا در ارسال فایل: ${e.message}`);
      } finally {
        btn.disabled = false;
      }
      return;
    }

    if (!text) return;
    btn.disabled = true;
    try {
      await api(`/api/chats/${state.activeChat.chat_id}/send-text`, {
        method: "POST",
        body: JSON.stringify({ text, reply_to_msg_id: state.replyToMsgId }),
      });
      $("composer-input").value = "";
      state.replyToMsgId = null;
      $("reply-strip").classList.add("hidden");
      showToast("✅ ارسال شد");
      await loadChatMessages();
      loadStatus();
    } catch (e) {
      showToast(`خطا: ${e.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  // Forward Modal
  async function openForwardIntoModal() {
    state.forwardMode = "into_chat";
    state.forwardSourceId = null;
    state.forwardSelectedIds.clear();
    $("forward-modal-title").textContent = "فروارد پیام به این پیوی";
    $("forward-step-sources").classList.remove("hidden");
    $("forward-step-messages").classList.add("hidden");
    $("forward-count").textContent = "0";
    $("modal-forward").classList.remove("hidden");
    await loadForwardSources();
  }

  async function openForwardOutModal(msgId) {
    state.forwardMode = "out_from_chat";
    state.forwardOutMsgId = msgId;
    state.forwardOutTargetChatId = null;
    $("forward-modal-title").textContent = "انتخاب مقصد برای فروارد این پیام";
    $("forward-step-sources").classList.remove("hidden");
    $("forward-step-messages").classList.add("hidden");
    $("forward-count").textContent = "1";
    $("modal-forward").classList.remove("hidden");
    await loadForwardSources();
  }

  async function loadForwardSources() {
    const q = $("forward-source-search").value.trim();
    const list = $("forward-sources-list");
    list.innerHTML = skeletonHtml(3);
    try {
      const data = await api(`/api/forward-sources?q=${encodeURIComponent(q)}`);
      list.innerHTML = "";
      for (const s of data.sources) {
        const el = document.createElement("div");
        el.className = "modal-item";
        const badge = s.type === "saved" ? "ذخیره‌شده" : s.type === "channel" ? "کانال" : s.type === "group" ? "گروه" : "شخصی";
        el.innerHTML = `<div class="row-between"><span>${escapeHtml(s.name)}${s.username ? ` <small class="muted ltr-inline" dir="ltr">@${escapeHtml(s.username)}</small>` : ""}</span><span class="badge badge-muted">${badge}</span></div>`;
        el.onclick = () => {
          if (state.forwardMode === "out_from_chat") {
            list.querySelectorAll(".modal-item").forEach((n) => n.classList.remove("selected"));
            el.classList.add("selected");
            state.forwardOutTargetChatId = s.id;
          } else {
            state.forwardSourceId = s.id;
            $("forward-source-title").textContent = s.name;
            $("forward-step-sources").classList.add("hidden");
            $("forward-step-messages").classList.remove("hidden");
            loadForwardSourceMessages();
          }
        };
        list.appendChild(el);
      }
    } catch (e) {
      list.innerHTML = `<div class="muted">خطا: ${escapeHtml(e.message)}</div>`;
    }
  }

  async function loadForwardSourceMessages() {
    if (!state.forwardSourceId) return;
    const q = $("forward-msg-search").value.trim();
    const list = $("forward-msgs-list");
    list.innerHTML = skeletonHtml(3);
    try {
      const data = await api(
        `/api/forward-sources/${encodeURIComponent(state.forwardSourceId)}/messages?q=${encodeURIComponent(q)}`
      );
      list.innerHTML = "";
      for (const m of data.messages) {
        const el = document.createElement("div");
        el.className = `modal-item ${state.forwardSelectedIds.has(m.id) ? "selected" : ""}`;
        const mediaLabels = { photo: "عکس", video: "ویدیو", voice: "ویس", document: "فایل" };
        const mLabel = mediaLabels[m.media_type] || m.media_type;
        const tag = m.media_type ? `[${mLabel}${m.file_name ? `: ${m.file_name}` : ""}] ` : "";
        el.textContent = `${tag}${(m.text || "پیام رسانه‌ای").slice(0, 120)}`;
        el.onclick = () => {
          if (state.forwardSelectedIds.has(m.id)) {
            state.forwardSelectedIds.delete(m.id);
            el.classList.remove("selected");
          } else {
            state.forwardSelectedIds.add(m.id);
            el.classList.add("selected");
          }
          $("forward-count").textContent = String(state.forwardSelectedIds.size);
        };
        list.appendChild(el);
      }
    } catch (e) {
      list.innerHTML = `<div class="muted">خطا: ${escapeHtml(e.message)}</div>`;
    }
  }

  async function confirmForward() {
    const dropAuthor = $("forward-drop-author").checked;
    try {
      if (state.forwardMode === "out_from_chat") {
        if (!state.forwardOutTargetChatId || !state.activeChat) {
          showToast("ابتدا مقصد را انتخاب کنید");
          return;
        }
        const targetId = state.forwardOutTargetChatId === "me" ? state.activeChat.chat_id : Number(state.forwardOutTargetChatId);
        await api(`/api/chats/${targetId}/forward`, {
          method: "POST",
          body: JSON.stringify({
            from_chat_id: state.activeChat.chat_id,
            message_ids: [state.forwardOutMsgId],
            drop_author: dropAuthor,
          }),
        });
      } else {
        if (!state.activeChat || !state.forwardSourceId || state.forwardSelectedIds.size === 0) {
          showToast("حداقل یک پیام انتخاب کنید");
          return;
        }
        await api(`/api/chats/${state.activeChat.chat_id}/forward`, {
          method: "POST",
          body: JSON.stringify({
            from_chat_id: state.forwardSourceId,
            message_ids: Array.from(state.forwardSelectedIds),
            drop_author: dropAuthor,
          }),
        });
      }
      $("modal-forward").classList.add("hidden");
      showToast("✅ فروارد انجام شد");
      await loadChatMessages();
      loadStatus();
    } catch (e) {
      showToast(`خطا در فروارد: ${e.message}`);
    }
  }

  // Drafts tab
  async function loadDrafts() {
    const list = $("drafts-list");
    list.innerHTML = skeletonHtml(3);
    try {
      const data = await api("/api/drafts?status=pending");
      const badge = $("nav-draft-badge");
      const bulkBar = $("drafts-bulk-bar");
      $("stat-pending").textContent = String(data.drafts.length);
      if (data.drafts.length > 0) {
        badge.textContent = String(data.drafts.length);
        badge.classList.remove("hidden");
        bulkBar.classList.remove("hidden");
        $("btn-approve-all").textContent = `تایید و ارسال همه (${data.drafts.length})`;
        $("btn-reject-all").textContent = `رد همه (${data.drafts.length})`;
      } else {
        badge.classList.add("hidden");
        bulkBar.classList.add("hidden");
      }
      if (!data.drafts.length) {
        list.innerHTML = `<div class="glass-card muted">هیچ پیش‌نویس در انتظار تاییدی وجود ندارد.</div>`;
        return;
      }
      list.innerHTML = "";
      for (const d of data.drafts) {
        const card = document.createElement("div");
        card.className = "glass-card";
        card.innerHTML = `
          <div class="row-between">
            <strong>${escapeHtml(d.student_name)}</strong>
            <span class="badge badge-green">${Math.round(d.confidence * 100)}%</span>
          </div>
          <div class="muted small-text mt-10">${escapeHtml(d.question_text.slice(0, 220))}</div>
          <textarea class="mt-10" rows="4">${escapeHtml(d.draft_reply)}</textarea>
          <div class="draft-actions">
            <button class="btn-primary small" data-act="approve">تایید و ارسال</button>
            <button class="btn-secondary small" data-act="edit">ارسال متن ویرایش‌شده</button>
            <button class="btn-secondary small" data-act="open">باز کردن چت</button>
            <button class="btn-danger small" data-act="reject">رد</button>
          </div>
        `;
        const ta = card.querySelector("textarea");
        card.querySelector('[data-act="approve"]').onclick = async () => {
          await api(`/api/drafts/${d.draft_id}/action`, { method: "POST", body: JSON.stringify({ action: "approve" }) });
          showToast("✅ ارسال شد");
          loadDrafts();
          loadStatus();
        };
        card.querySelector('[data-act="edit"]').onclick = async () => {
          await api(`/api/drafts/${d.draft_id}/action`, {
            method: "POST",
            body: JSON.stringify({ action: "edit", text: ta.value, learn: true }),
          });
          showToast("✅ متن اصلاح‌شده ارسال و ذخیره شد");
          loadDrafts();
          loadStatus();
        };
        card.querySelector('[data-act="open"]').onclick = () => openChat({ chat_id: d.chat_id, name: d.student_name, username: "" });
        card.querySelector('[data-act="reject"]').onclick = async () => {
          await api(`/api/drafts/${d.draft_id}/action`, { method: "POST", body: JSON.stringify({ action: "reject" }) });
          showToast("❌ رد شد");
          loadDrafts();
          loadStatus();
        };
        list.appendChild(card);
      }
    } catch (e) {
      list.innerHTML = `<div class="glass-card muted">خطا: ${escapeHtml(e.message)}</div>`;
    }
  }

  // KB tab
  async function loadKB() {
    const q = $("kb-search").value.trim();
    const list = $("kb-list");
    list.innerHTML = skeletonHtml(4);
    try {
      const data = await api(`/api/kb?q=${encodeURIComponent(q)}`);
      list.innerHTML = "";
      for (const e of data.entries) {
        const fwdsCount = (e.recommended_forwards || []).length;
        const card = document.createElement("div");
        card.className = "glass-card";
        card.innerHTML = `
          <div class="row-between">
            <div class="row-gap">
              <span class="badge">${escapeHtml(e.category)}</span>
              ${fwdsCount > 0 ? `<span class="badge badge-cyan">${fwdsCount} فروارد متصل</span>` : ""}
            </div>
            <button class="btn-danger small">حذف</button>
          </div>
          <div class="mt-10" style="font-weight:700;font-size:13px">${escapeHtml(e.problem_summary)}</div>
          <div class="muted small-text mt-10">${escapeHtml(e.canonical_answer.slice(0, 260))}</div>
        `;
        card.querySelector("button").onclick = async () => {
          await api(`/api/kb/${e.id}`, { method: "DELETE" });
          showToast("حذف شد");
          loadKB();
          loadStatus();
        };
        list.appendChild(card);
      }
    } catch (err) {
      list.innerHTML = `<div class="glass-card muted">خطا: ${escapeHtml(err.message)}</div>`;
    }
  }

  async function addKB() {
    const question = $("kb-new-q").value.trim();
    const answer = $("kb-new-a").value.trim();
    const category = $("kb-new-cat").value.trim() || "یادگیری دستی";
    if (!question || !answer) {
      showToast("سوال و پاسخ را وارد کنید");
      return;
    }
    await api("/api/kb/learn", { method: "POST", body: JSON.stringify({ question, answer, category }) });
    $("kb-new-q").value = "";
    $("kb-new-a").value = "";
    showToast("✅ به دیتابیس اضافه شد");
    loadKB();
    loadStatus();
  }

  async function loadGroups() {
    const list = $("groups-list");
    list.innerHTML = skeletonHtml(2);
    try {
      const data = await api("/api/groups");
      list.innerHTML = "";
      for (const g of data.groups) {
        const row = document.createElement("label");
        row.className = "group-row";
        row.innerHTML = `
          <span>${escapeHtml(g.name)}</span>
          <input type="checkbox" value="${g.chat_id}" ${g.is_monitored ? "checked" : ""} />
        `;
        list.appendChild(row);
      }
    } catch (e) {
      list.innerHTML = `<div class="muted small-text">خطا: ${escapeHtml(e.message)}</div>`;
    }
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Bind UI events
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".nav-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-view").forEach((v) => v.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      $(`view-${tab}`).classList.add("active");
      if (tab === "inbox") loadInbox();
      if (tab === "drafts") loadDrafts();
      if (tab === "kb") loadKB();
      if (tab === "settings") { loadStatus(); loadGroups(); }
    };
  });

  document.querySelectorAll(".pill").forEach((p) => {
    p.onclick = () => {
      document.querySelectorAll(".pill").forEach((x) => x.classList.remove("active"));
      p.classList.add("active");
      state.filter = p.dataset.filter;
      loadInbox();
    };
  });

  $("btn-refresh-global").onclick = () => { loadStatus(); loadInbox({ fresh: true }); };
  $("btn-resolve-user").onclick = async () => {
    clearTimeout(inboxSearchTimer);
    const q = $("inbox-search").value.trim();
    const chats = await loadInbox();
    if (q && chats.length === 0 && (q.startsWith("@") || /^-?\d+$/.test(q))) {
      await resolveAndOpen();
    }
  };
  $("inbox-search").addEventListener("input", () => {
    clearTimeout(inboxSearchTimer);
    inboxSearchTimer = setTimeout(() => loadInbox(), 350);
  });
  $("inbox-search").addEventListener("search", () => {
    clearTimeout(inboxSearchTimer);
    loadInbox();
  });
  $("inbox-search").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      clearTimeout(inboxSearchTimer);
      loadInbox();
    }
  });
  function confirmAction(msg) {
    return new Promise((resolve) => {
      if (tg && typeof tg.showConfirm === "function") {
        try {
          tg.showConfirm(msg, (ok) => resolve(Boolean(ok)));
          return;
        } catch (_) {}
      }
      resolve(window.confirm(msg));
    });
  }

  async function runBulkDraftAction(action, confirmMsg) {
    const ok = await confirmAction(confirmMsg);
    if (!ok) return;
    const btnApp = $("btn-approve-all");
    const btnRej = $("btn-reject-all");
    btnApp.disabled = true;
    btnRej.disabled = true;
    try {
      const res = await api("/api/drafts/bulk-action", {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      if (action === "approve_all") {
        showToast(`✅ ${res.processed} پیش‌نویس تایید و ارسال شد${res.failed ? ` (${res.failed} ناموفق)` : ""}`);
      } else {
        showToast(`❌ ${res.processed} پیش‌نویس رد شد`);
      }
      await loadDrafts();
      await loadStatus();
    } catch (err) {
      showToast(`خطا: ${err.message}`);
    } finally {
      btnApp.disabled = false;
      btnRej.disabled = false;
    }
  }

  $("btn-refresh-drafts").onclick = loadDrafts;
  $("btn-approve-all").onclick = () => runBulkDraftAction("approve_all", "آیا مطمئن هستید همه پیش‌نویس‌های در انتظار تایید و ارسال شوند؟");
  $("btn-reject-all").onclick = () => runBulkDraftAction("reject_all", "آیا مطمئن هستید همه پیش‌نویس‌های در انتظار رد شوند؟");
  $("btn-kb-add").onclick = addKB;
  $("btn-kb-search").onclick = loadKB;

  $("btn-mode-approve").onclick = async () => {
    await api("/api/settings/mode", { method: "POST", body: JSON.stringify({ mode: "approve" }) });
    showToast("حالت روی نیمه‌خودکار تنظیم شد");
    loadStatus();
  };
  $("btn-mode-auto").onclick = async () => {
    await api("/api/settings/mode", { method: "POST", body: JSON.stringify({ mode: "auto" }) });
    showToast("حالت روی تمام‌خودکار تنظیم شد");
    loadStatus();
  };
  $("btn-save-groups").onclick = async () => {
    const ids = Array.from(document.querySelectorAll("#groups-list input:checked")).map((i) => Number(i.value));
    await api("/api/settings/groups", { method: "POST", body: JSON.stringify({ group_ids: ids }) });
    showToast("✅ گروه‌های تحت نظر ذخیره شدند");
  };

  $("btn-chat-back").onclick = () => {
    $("view-chat").classList.add("hidden");
    state.activeChat = null;
    loadStatus();
    loadInbox();
  };
  $("btn-ai-draft").onclick = requestAiDraft;
  $("btn-ai-close").onclick = () => $("ai-panel").classList.add("hidden");
  $("btn-ai-copy").onclick = () => {
    $("composer-input").value = $("ai-draft-text").value;
    $("ai-panel").classList.add("hidden");
  };
  $("btn-ai-send").onclick = sendAiDraftDirectly;

  $("btn-analyze-chat").onclick = openAnalyzeModal;
  $("btn-close-analyze").onclick = () => $("modal-analyze").classList.add("hidden");
  $("btn-cancel-analyze").onclick = () => $("modal-analyze").classList.add("hidden");
  $("btn-save-analyze").onclick = saveAnalyzeToKB;

  $("btn-cancel-reply").onclick = () => {
    state.replyToMsgId = null;
    $("reply-strip").classList.add("hidden");
  };
  $("btn-pick-photo").onclick = () => $("file-photo").click();
  $("btn-pick-video").onclick = () => $("file-media").click();
  $("file-photo").onchange = (e) => handleFilePicked(e.target.files[0]);
  $("file-media").onchange = (e) => handleFilePicked(e.target.files[0]);
  $("btn-cancel-attach").onclick = clearAttachment;
  $("btn-send").onclick = sendComposer;

  $("btn-open-forward").onclick = openForwardIntoModal;
  $("btn-close-forward").onclick = () => $("modal-forward").classList.add("hidden");
  $("forward-source-search").addEventListener("input", loadForwardSources);
  $("btn-forward-back-sources").onclick = () => {
    $("forward-step-messages").classList.add("hidden");
    $("forward-step-sources").classList.remove("hidden");
  };
  $("btn-forward-msg-search").onclick = loadForwardSourceMessages;
  $("btn-confirm-forward").onclick = confirmForward;

  // Liquid Glass Traveling Lens & Pointer Sheen
  function moveGlassLens(container, lensEl, activeEl) {
    if (!container || !lensEl || !activeEl) return;
    const cRect = container.getBoundingClientRect();
    const aRect = activeEl.getBoundingClientRect();
    if (!cRect.width || !aRect.width) return;
    const offsetX = aRect.left - cRect.left;
    lensEl.style.width = `${Math.round(aRect.width)}px`;
    lensEl.style.transform = `translate3d(${Math.round(offsetX)}px, 0, 0)`;
    lensEl.style.opacity = "1";
  }

  function syncGlassLenses() {
    const nav = $("bottom-nav");
    const navLens = $("nav-glass-lens");
    if (nav && navLens) {
      moveGlassLens(nav, navLens, nav.querySelector(".nav-btn.active"));
    }
    const pills = document.querySelector(".filter-pills");
    const pillLens = $("pill-glass-lens");
    if (pills && pillLens) {
      moveGlassLens(pills, pillLens, pills.querySelector(".pill.active"));
    }
  }

  function initLiquidGlass() {
    document.querySelectorAll(".btn-ai, .btn-analyze, .btn-secondary, .icon-btn").forEach((el) => {
      el.classList.add("lg-sheen");
      el.addEventListener("pointermove", (e) => {
        const r = el.getBoundingClientRect();
        el.style.setProperty("--lg-x", `${e.clientX - r.left}px`);
        el.style.setProperty("--lg-y", `${e.clientY - r.top}px`);
      });
    });
    document.querySelectorAll("#bottom-nav .nav-btn, .filter-pills .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        haptic("select");
        requestAnimationFrame(syncGlassLenses);
      });
    });
    ["btn-send", "btn-ai-draft", "btn-ai-send", "btn-analyze-chat"].forEach((id) => {
      const el = $(id);
      if (el) el.addEventListener("click", () => haptic("light"));
    });
    window.addEventListener("resize", syncGlassLenses);
    requestAnimationFrame(syncGlassLenses);
    setTimeout(syncGlassLenses, 180);
  }

  (async function init() {
    initLiquidGlass();
    const ok = await authenticate();
    if (!ok) return;
    await loadStatus();
    await loadInbox();
    syncGlassLenses();
    const params = new URLSearchParams(window.location.search);
    const chatParam = params.get("chat");
    if (chatParam) {
      try {
        const resolved = await api(`/api/chats/resolve?target=${encodeURIComponent(chatParam)}`);
        openChat(resolved);
      } catch (_) {}
    }
  })();
})();
