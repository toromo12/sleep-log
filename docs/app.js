/* Sleep Advice PWA Dashboard Script
 * Renders docs/data.json (including Prof. Yanagisawa's circadian/SJL metrics,
 * subtractive sleep hygiene timeline, and dynamic advice), 7-day Chart.js bar chart,
 * and manages Service Worker registration & Web Push subscription.
 */

(() => {
  "use strict";

  const DATA_URL = "./data.json";
  const VAPID_KEY_URL = "./vapid-public-key.txt";
  const WEEKDAYS_JA = ["日", "月", "火", "水", "木", "金", "土"];

  let sleepChart = null;
  let currentData = null;
  let swRegistration = null;

  const $ = (id) => document.getElementById(id);

  function formatDurationJa(minutes) {
    if (minutes === null || minutes === undefined || Number.isNaN(minutes)) {
      return "--";
    }
    const rounded = Math.max(0, Math.round(minutes));
    const h = Math.floor(rounded / 60);
    const m = rounded % 60;
    if (h > 0) {
      return `${h}時間${m}分`;
    }
    return `${m}分`;
  }

  function formatDurationShort(minutes) {
    const rounded = Math.max(0, Math.round(minutes));
    const h = Math.floor(rounded / 60);
    const m = rounded % 60;
    if (m === 0) return `${h}h`;
    return `${h}h${String(m).padStart(2, "0")}m`;
  }

  function formatDateJa(isoDate) {
    if (!isoDate) return "--";
    const parts = isoDate.split("-").map(Number);
    if (parts.length !== 3) return isoDate;
    const d = new Date(parts[0], parts[1] - 1, parts[2]);
    return `${parts[1]}/${parts[2]} (${WEEKDAYS_JA[d.getDay()]})`;
  }

  function formatTimestampJa(isoString, tzName = "Asia/Tokyo") {
    if (!isoString) return "--";
    const d = new Date(isoString);
    if (Number.isNaN(d.getTime())) return isoString;
    const parts = new Intl.DateTimeFormat("ja-JP", {
      timeZone: tzName,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(d);
    const get = (type) => (parts.find((p) => p.type === type) || {}).value || "00";
    const tzSuffix = tzName === "Asia/Tokyo" ? " JST" : "";
    return `${get("year")}/${get("month")}/${get("day")} ${get("hour")}:${get("minute")}${tzSuffix}`;
  }

  function hexToRgba(hex, alpha) {
    if (!hex || !hex.startsWith("#") || (hex.length !== 7 && hex.length !== 4)) {
      return `rgba(148, 163, 184, ${alpha})`;
    }
    let full = hex.slice(1);
    if (full.length === 3) {
      full = full.split("").map((c) => c + c).join("");
    }
    const r = parseInt(full.slice(0, 2), 16);
    const g = parseInt(full.slice(2, 4), 16);
    const b = parseInt(full.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
  }

  function renderStars(container, count) {
    container.innerHTML = "";
    if (!count) {
      container.setAttribute("aria-label", "評価なし");
      return;
    }
    const clamped = Math.max(1, Math.min(5, Math.round(count)));
    container.setAttribute("aria-label", `5段階評価中 ${clamped}`);

    for (let i = 1; i <= 5; i++) {
      const filled = i <= clamped;
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 24 24");
      svg.setAttribute("aria-hidden", "true");
      svg.classList.add("star-icon", filled ? "star-filled" : "star-empty");

      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute(
        "d",
        "M12 2.4l2.92 5.92 6.53.95-4.72 4.6 1.11 6.5L12 17.3l-5.84 3.07 1.11-6.5-4.72-4.6 6.53-.95L12 2.4z"
      );
      path.setAttribute("fill", "currentColor");
      svg.appendChild(path);
      container.appendChild(svg);
    }
  }

  const MONTH_ORDER = [
    "m01",
    "m02",
    "m03",
    "m04",
    "m05",
    "m06",
    "m07",
    "m08",
    "m09",
    "m10",
    "m11",
    "m12",
  ];

  const MONTH_META = {
    m01: { label: "🎍 1月", title: "お正月" },
    m02: { label: "🍫 2月", title: "雪＆バレンタイン" },
    m03: { label: "🎎 3月", title: "桃の節句" },
    m04: { label: "🌸 4月", title: "桜" },
    m05: { label: "🎏 5月", title: "新緑＆端午" },
    m06: { label: "☔ 6月", title: "あじさい梅雨" },
    m07: { label: "🎋 7月", title: "七夕＆星空" },
    m08: { label: "🌻 8月", title: "夏祭り" },
    m09: { label: "🌕 9月", title: "お月見" },
    m10: { label: "🎃 10月", title: "ハロウィン" },
    m11: { label: "🍁 11月", title: "紅葉" },
    m12: { label: "🎄 12月", title: "クリスマス" },
  };

  function getJstMonthDay(isoDate) {
    let month;
    let day;
    if (isoDate && /^\d{4}-\d{2}-\d{2}$/.test(isoDate)) {
      const parts = isoDate.split("-").map(Number);
      month = parts[1];
      day = parts[2];
    } else {
      const parts = new Intl.DateTimeFormat("ja-JP", {
        timeZone: "Asia/Tokyo",
        month: "numeric",
        day: "numeric",
      }).formatToParts(new Date());
      month = Number((parts.find((p) => p.type === "month") || {}).value || 12);
      day = Number((parts.find((p) => p.type === "day") || {}).value || 18);
    }
    const mm = String(Math.max(1, Math.min(12, month))).padStart(2, "0");
    const dd = String(Math.max(1, Math.min(31, day))).padStart(2, "0");
    return { month, day, monthKey: `m${mm}`, mmdd: `${mm}-${dd}` };
  }

  function detectSeasonFromDate(isoDate) {
    return getJstMonthDay(isoDate).monthKey;
  }

  function getDailyFirstLine(isoDate) {
    const { mmdd } = getJstMonthDay(isoDate);
    if (window.NEMURIN_DAILY_LINES && window.NEMURIN_DAILY_LINES[mmdd]) {
      return window.NEMURIN_DAILY_LINES[mmdd];
    }
    return null;
  }

  let autoSeason = detectSeasonFromDate(null);
  let manualSeason = null;
  let currentSeason = autoSeason;

  function applySeason(seasonKey, isManual = false) {
    currentSeason = MONTH_META[seasonKey] ? seasonKey : "m12";
    document.body.setAttribute("data-season", currentSeason);
    const heroCard = $("hero-card");
    if (heroCard) {
      heroCard.setAttribute("data-season", currentSeason);
    }
    const badge = $("season-badge");
    if (badge) {
      const meta = MONTH_META[currentSeason];
      badge.textContent = isManual ? `${meta.label} ↻` : meta.label;
      badge.title = `${meta.title}（タップで12ヶ月きせかえ）`;
    }
  }

  function handleCycleSeason() {
    const idx = MONTH_ORDER.indexOf(currentSeason);
    const next = MONTH_ORDER[(idx + 1) % MONTH_ORDER.length];
    manualSeason = next === autoSeason ? null : next;
    applySeason(next, manualSeason !== null);

    const speechEl = $("nemurin-speech");
    if (!speechEl) return;

    // Returning to the current month restores today's 365-day first-line greeting
    if (manualSeason === null) {
      const dailyLine = getDailyFirstLine(currentData && currentData.date);
      if (dailyLine) {
        speechEl.textContent = dailyLine;
        lastNemurinLine = dailyLine;
        return;
      }
    }

    // Previewing another month shows that month's representative greeting
    const monthLines = (window.NEMURIN_MONTH_LINES && window.NEMURIN_MONTH_LINES[currentSeason]) || [];
    if (monthLines.length) {
      speechEl.textContent = monthLines[0];
      lastNemurinLine = monthLines[0];
    }
  }

  const FALLBACK_NEMURIN_LINES = {
    good: ["ばっちりフル充電！今夜もこの調子♪"],
    slightly_short: ["ふぁ…今夜は少しだけ早めに寝よっか"],
    accumulating: ["眠気ぐもが重くなってきたよ…"],
    recovery_needed: ["もうヘトヘト…今夜はすぐ布団に入ろう！"],
    unsynced: ["あれっ、きろくが見つからないよ…？"],
  };

  function getNemurinLinesMap() {
    return window.NEMURIN_LINES || FALLBACK_NEMURIN_LINES;
  }

  let currentMood = "slightly_short";
  const nemurinDecks = {};
  let lastNemurinLine = "";

  function drawNextNemurinLine(mood) {
    const map = getNemurinLinesMap();
    const basePool = map[mood] || map.slightly_short || FALLBACK_NEMURIN_LINES.slightly_short;
    const monthExtras =
      (window.NEMURIN_MONTH_LINES && window.NEMURIN_MONTH_LINES[currentSeason]) || [];
    const deckKey = `${mood}__${currentSeason}`;
    const pool = basePool.concat(monthExtras);
    if (!pool.length) return "";
    if (!nemurinDecks[deckKey] || nemurinDecks[deckKey].length === 0) {
      const copy = pool.slice();
      for (let i = copy.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [copy[i], copy[j]] = [copy[j], copy[i]];
      }
      if (copy.length > 1 && copy[copy.length - 1] === lastNemurinLine) {
        [copy[0], copy[copy.length - 1]] = [copy[copy.length - 1], copy[0]];
      }
      nemurinDecks[deckKey] = copy;
    }
    const line = nemurinDecks[deckKey].pop();
    lastNemurinLine = line;
    return line;
  }

  function renderNemurinAndDebtMeter(data) {
    const rec = data.recommendation || {};
    const status = rec.status || {};
    const debt = data.debt || {};
    const totalDebt = Number(debt.total_debt_min || 0);
    const linesMap = getNemurinLinesMap();

    autoSeason = detectSeasonFromDate(data.date);
    applySeason(manualSeason || autoSeason, manualSeason !== null);

    const moodKey =
      data.synced === false
        ? "unsynced"
        : status.key || (totalDebt <= 0 ? "good" : totalDebt >= 120 ? "recovery_needed" : totalDebt >= 60 ? "accumulating" : "slightly_short");

    currentMood = linesMap[moodKey] ? moodKey : "slightly_short";

    const heroCard = $("hero-card");
    if (heroCard) {
      heroCard.setAttribute("data-mood", currentMood);
    }

    const speechEl = $("nemurin-speech");
    if (speechEl) {
      const dailyFirst = getDailyFirstLine(data.date);
      if (dailyFirst) {
        speechEl.textContent = dailyFirst;
        lastNemurinLine = dailyFirst;
      } else {
        speechEl.textContent = drawNextNemurinLine(currentMood);
      }
    }

    const fillEl = $("debt-meter-fill");
    const statusEl = $("debt-meter-status");
    if (!fillEl || !statusEl) return;

    if (data.synced === false) {
      fillEl.className = "debt-meter-fill is-unsynced";
      fillEl.style.width = "22%";
      statusEl.textContent = "同期待ち";
      statusEl.style.color = "var(--status-muted)";
      return;
    }

    if (totalDebt <= 0) {
      fillEl.className = "debt-meter-fill is-clear";
      fillEl.style.width = "100%";
      statusEl.textContent = "負債ゼロ ✨ フル充電";
      statusEl.style.color = "var(--status-good)";
    } else if (totalDebt < 60) {
      const pct = Math.max(18, Math.min(100, (totalDebt / 180) * 100));
      fillEl.className = "debt-meter-fill is-mild";
      fillEl.style.width = `${pct.toFixed(1)}%`;
      statusEl.textContent = `蓄積 -${totalDebt}分（軽め）`;
      statusEl.style.color = "var(--status-warn)";
    } else if (totalDebt < 120) {
      const pct = Math.max(42, Math.min(100, (totalDebt / 180) * 100));
      fillEl.className = "debt-meter-fill is-mid";
      fillEl.style.width = `${pct.toFixed(1)}%`;
      statusEl.textContent = `蓄積 -${totalDebt}分（重め）`;
      statusEl.style.color = "var(--status-orange)";
    } else {
      const pct = Math.max(76, Math.min(100, (totalDebt / 180) * 100));
      fillEl.className = "debt-meter-fill is-heavy";
      fillEl.style.width = `${pct.toFixed(1)}%`;
      statusEl.textContent = `蓄積 -${totalDebt}分（要回復！）`;
      statusEl.style.color = "var(--status-alert)";
    }
  }

  function handleNemurinPoke() {
    const btn = $("nemurin-btn");
    const speechEl = $("nemurin-speech");
    if (!btn) return;

    btn.classList.remove("is-poked");
    // Force reflow so rapid taps replay the spring bounce cleanly
    void btn.offsetWidth;
    btn.classList.add("is-poked");

    if (speechEl) {
      speechEl.textContent = drawNextNemurinLine(currentMood);
    }

    window.setTimeout(() => {
      btn.classList.remove("is-poked");
    }, 600);
  }

  function renderHero(data) {
    const rec = data.recommendation || {};
    const status = rec.status || {};

    $("header-date").textContent = `${formatDateJa(data.date)} 時点のガイド`;
    $("rec-bedtime").textContent = rec.bedtime || "--:--";
    $("rec-wind-down").textContent = rec.wind_down_time || "--:--";
    $("rec-wake-time").textContent = rec.target_wake_time || "--:--";
    $("rec-wake-kind").textContent = rec.is_weekend_tomorrow ? "休日" : "平日";
    $("rec-sleep-duration").textContent = formatDurationJa(rec.recommended_sleep_min);

    const adjustParts = [];
    if (rec.debt_repay_min > 0) {
      adjustParts.push(`負債 +${rec.debt_repay_min}分`);
    }
    if (rec.quality_bonus_min > 0) {
      adjustParts.push(`質回復 +${rec.quality_bonus_min}分`);
    }
    $("rec-sleep-adjust").textContent =
      adjustParts.length > 0 ? adjustParts.join(" / ") : "基準どおり";

    const badge = $("status-badge");
    badge.textContent = status.label || "--";
    const statusColor = status.color || "#94a3b8";
    badge.style.color = statusColor;
    badge.style.backgroundColor = hexToRgba(statusColor, 0.15);

    $("status-comment").textContent = status.comment || "";

    renderNemurinAndDebtMeter(data);

    const banner = $("unsynced-banner");
    if (data.synced === false) {
      banner.classList.remove("hidden");
      $("unsynced-reason-text").textContent =
        data.unsynced_reason || "直近の睡眠記録が見つかりませんでした。";
    } else {
      banner.classList.add("hidden");
    }
  }

  function renderLatestSummary(data) {
    const latest = data.latest_sleep;
    const debt = data.debt || {};
    const rhythm = data.rhythm || {};

    if (!latest) {
      $("latest-meta").textContent = "記録なし";
      renderStars($("latest-stars"), 0);
      $("latest-body").classList.add("hidden");
      $("latest-empty").classList.remove("hidden");
      return;
    }

    $("latest-body").classList.remove("hidden");
    $("latest-empty").classList.add("hidden");

    const windowStr =
      latest.bedtime && latest.wake_time
        ? `${latest.bedtime} – ${latest.wake_time}`
        : "";
    $("latest-meta").textContent = `${formatDateJa(latest.date)}${windowStr ? ` ・ ${windowStr}` : ""}`;
    renderStars($("latest-stars"), latest.stars);

    $("latest-duration").textContent = formatDurationJa(latest.sleep_min);

    const pct = Number(latest.achievement_pct || 0);
    const achEl = $("latest-achievement");
    achEl.textContent = `${pct.toFixed(1)}%`;
    achEl.className = "cell-value large";
    const fillEl = $("achievement-fill");
    fillEl.style.width = `${Math.min(100, Math.max(0, pct))}%`;

    if (pct >= 100) {
      achEl.classList.add("is-good");
      fillEl.style.background = "var(--status-good)";
    } else if (pct >= 90) {
      achEl.classList.add("is-warn");
      fillEl.style.background = "var(--status-warn)";
    } else {
      achEl.classList.add("is-alert");
      fillEl.style.background = "var(--status-alert)";
    }

    const lookback = debt.lookback_days || 3;
    $("debt-label").textContent = `直近${lookback}日間の睡眠負債`;
    const totalDebt = Number(debt.total_debt_min || 0);
    const debtEl = $("debt-total");
    const repayEl = $("debt-repay-days");
    debtEl.className = "cell-value";
    if (totalDebt <= 0) {
      debtEl.textContent = "0分（良好）";
      debtEl.classList.add("is-good");
      repayEl.textContent = "貯金は不可・維持を継続";
    } else {
      debtEl.textContent = `-${totalDebt}分`;
      debtEl.classList.add(totalDebt >= 60 ? "is-alert" : "is-warn");
      const estDays = rhythm.repay_days_estimate;
      repayEl.textContent = estDays ? `完済目安：約${estDays}日` : "";
    }

    const deepEl = $("latest-deep-ratio");
    deepEl.className = "cell-value";
    if (latest.has_stages && latest.deep_ratio_pct !== null && latest.deep_ratio_pct !== undefined) {
      deepEl.textContent = `${Number(latest.deep_ratio_pct).toFixed(1)}%`;
      if (latest.deep_ratio_pct >= 20) {
        deepEl.classList.add("is-good");
      } else {
        deepEl.classList.add("is-warn");
      }
    } else {
      deepEl.textContent = "計測なし";
    }

    const factorStrip = $("star-factors");
    factorStrip.innerHTML = "";
    const factors = Array.isArray(latest.star_factors) ? latest.star_factors : [];
    factors.forEach((f) => {
      const chip = document.createElement("span");
      chip.className = `factor-chip tone-${f.tone || "info"}`;
      chip.textContent = f.label;
      factorStrip.appendChild(chip);
    });
  }

  function renderRhythm(data) {
    const rhythm = data.rhythm || {};
    const sjlMin = rhythm.social_jetlag_min;

    const badge = $("sjl-badge");
    badge.textContent = rhythm.social_jetlag_label || "計測中";
    const color = rhythm.social_jetlag_color || "#94a3b8";
    badge.style.color = color;
    badge.style.backgroundColor = hexToRgba(color, 0.15);

    const sjlValEl = $("sjl-value");
    const marker = $("sjl-marker");
    if (sjlMin === null || sjlMin === undefined) {
      sjlValEl.textContent = "計測中";
      sjlValEl.style.color = "var(--text-secondary)";
      marker.classList.add("hidden");
    } else {
      sjlValEl.textContent = formatDurationJa(sjlMin);
      sjlValEl.style.color = color;
      // Scale spans 0..180 min across 3 equal visual zones (0-60, 60-120, 120-180+)
      const pct = Math.min(98, Math.max(2, (sjlMin / 180) * 100));
      marker.style.left = `${pct.toFixed(1)}%`;
      marker.classList.remove("hidden");
    }

    $("sjl-note").textContent =
      rhythm.social_jetlag_note ||
      "平日と休日の睡眠中央時刻の差から体内時計の安定度を評価します。";

    $("rhythm-weekday-mid").textContent = rhythm.weekday_midpoint || "--:--";
    $("rhythm-weekday-count").textContent = rhythm.weekday_count
      ? `直近${rhythm.weekday_count}日平均`
      : "記録待ち";

    $("rhythm-weekend-mid").textContent = rhythm.weekend_midpoint || "--:--";
    $("rhythm-weekend-count").textContent = rhythm.weekend_count
      ? `直近${rhythm.weekend_count}日平均`
      : "記録待ち";

    $("rhythm-regularity").textContent = rhythm.regularity_label || "計測中";
    $("rhythm-spread").textContent =
      rhythm.midpoint_spread_min !== null && rhythm.midpoint_spread_min !== undefined
        ? `変動幅 ${rhythm.midpoint_spread_min}分`
        : "2日以上で算出";
  }

  function renderTimelineAndAdvice(data) {
    const timelineEl = $("action-timeline");
    timelineEl.innerHTML = "";
    const items = Array.isArray(data.action_timeline) ? data.action_timeline : [];

    items.forEach((item) => {
      const li = document.createElement("li");
      li.className = "timeline-item";
      if (item.key === "wind_down" || item.key === "bedtime") {
        li.classList.add("is-highlight");
      } else if (item.key === "morning_light") {
        li.classList.add("is-morning");
      }

      const timeSpan = document.createElement("span");
      timeSpan.className = "timeline-time";
      timeSpan.textContent = item.time || "--:--";

      const rail = document.createElement("div");
      rail.className = "timeline-rail";
      rail.setAttribute("aria-hidden", "true");
      const dot = document.createElement("span");
      dot.className = "timeline-dot";
      rail.appendChild(dot);

      const content = document.createElement("div");
      content.className = "timeline-content";
      const title = document.createElement("p");
      title.className = "timeline-title";
      title.textContent = item.title || "";
      const detail = document.createElement("p");
      detail.className = "timeline-detail";
      detail.textContent = item.detail || "";
      content.appendChild(title);
      content.appendChild(detail);

      li.appendChild(timeSpan);
      li.appendChild(rail);
      li.appendChild(content);
      timelineEl.appendChild(li);
    });

    const adviceEl = $("yanagisawa-advice");
    adviceEl.innerHTML = "";
    const tips = Array.isArray(data.yanagisawa_advice) ? data.yanagisawa_advice : [];
    tips.forEach((tip) => {
      const box = document.createElement("article");
      box.className = `advice-item tone-${tip.tone || "info"}`;

      const top = document.createElement("div");
      top.className = "advice-top";
      const tag = document.createElement("span");
      tag.className = "advice-tag";
      tag.textContent = tip.principle || "睡眠理論";
      const title = document.createElement("h4");
      title.className = "advice-title";
      title.textContent = tip.title || "";
      top.appendChild(tag);
      top.appendChild(title);

      const body = document.createElement("p");
      body.className = "advice-body";
      body.textContent = tip.body || "";

      box.appendChild(top);
      box.appendChild(body);
      adviceEl.appendChild(box);
    });
  }

  function renderStages(data) {
    const latest = data.latest_sleep;
    const stages = latest && latest.stages ? latest.stages : null;
    const totalTracked = stages
      ? stages.deep_min + stages.light_min + stages.rem_min + stages.awake_min
      : 0;

    if (!latest || !latest.has_stages || totalTracked <= 0) {
      $("stages-content").classList.add("hidden");
      $("stages-empty").classList.remove("hidden");
      $("stages-total-label").textContent = "--";
      return;
    }

    $("stages-content").classList.remove("hidden");
    $("stages-empty").classList.add("hidden");
    $("stages-total-label").textContent = `総計測 ${formatDurationJa(totalTracked)}`;

    const pctOf = (min) => (totalTracked > 0 ? (min / totalTracked) * 100 : 0);

    $("bar-deep").style.width = `${pctOf(stages.deep_min).toFixed(2)}%`;
    $("bar-light").style.width = `${pctOf(stages.light_min).toFixed(2)}%`;
    $("bar-rem").style.width = `${pctOf(stages.rem_min).toFixed(2)}%`;
    $("bar-awake").style.width = `${pctOf(stages.awake_min).toFixed(2)}%`;

    const fmtStage = (min) => `${min}分 (${pctOf(min).toFixed(0)}%)`;
    $("stage-deep-val").textContent = fmtStage(stages.deep_min);
    $("stage-light-val").textContent = fmtStage(stages.light_min);
    $("stage-rem-val").textContent = fmtStage(stages.rem_min);
    $("stage-awake-val").textContent = fmtStage(stages.awake_min);
  }

  function renderChart(data) {
    const canvas = $("sleep-chart");
    if (!canvas || typeof window.Chart === "undefined") {
      return;
    }

    const history = Array.isArray(data.history_7d) ? data.history_7d : [];
    const targetMin = Number((data.config && data.config.target_sleep_min) || 450);
    const targetHours = targetMin / 60;

    $("chart-target-label").textContent = `目標 ${formatDurationJa(targetMin)}`;

    const labels = history.map((d) => d.label || formatDateJa(d.date));
    const valuesHours = history.map((d) =>
      d.has_data && d.sleep_min !== null ? Number((d.sleep_min / 60).toFixed(2)) : null
    );
    const barColors = history.map((d) => {
      if (!d.has_data || d.sleep_min === null) return "rgba(148, 163, 184, 0.2)";
      const ratio = d.sleep_min / targetMin;
      if (ratio >= 1.0) return "#34d399";
      if (ratio >= 0.9) return "#fbbf24";
      return "#f87171";
    });

    const maxDataHour = valuesHours.reduce(
      (acc, v) => (v !== null && v > acc ? v : acc),
      targetHours
    );
    const yMax = Math.max(9, Math.ceil(maxDataHour + 1));

    const targetLinePlugin = {
      id: "targetSleepLine",
      afterDatasetsDraw(chart) {
        const {
          ctx,
          chartArea: { left, right },
          scales: { y },
        } = chart;
        const yPos = y.getPixelForValue(targetHours);
        ctx.save();
        ctx.beginPath();
        ctx.setLineDash([5, 5]);
        ctx.lineWidth = 1.5;
        ctx.strokeStyle = "rgba(248, 250, 252, 0.65)";
        ctx.moveTo(left, yPos);
        ctx.lineTo(right, yPos);
        ctx.stroke();

        ctx.setLineDash([]);
        ctx.font = '600 10px "Inter", "Noto Sans JP", sans-serif';
        ctx.fillStyle = "rgba(248, 250, 252, 0.78)";
        ctx.textAlign = "right";
        ctx.fillText(`目標 ${formatDurationShort(targetMin)}`, right - 2, yPos - 6);
        ctx.restore();
      },
    };

    if (sleepChart) {
      sleepChart.destroy();
    }

    sleepChart = new window.Chart(canvas.getContext("2d"), {
      type: "bar",
      data: {
        labels,
        datasets: [
          {
            label: "睡眠時間",
            data: valuesHours,
            backgroundColor: barColors,
            borderRadius: 7,
            borderSkipped: false,
            maxBarThickness: 28,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: {
          duration: 420,
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: "#0f172a",
            borderColor: "rgba(255, 255, 255, 0.14)",
            borderWidth: 1,
            titleColor: "#f8fafc",
            bodyColor: "#cbd5e1",
            padding: 10,
            cornerRadius: 10,
            displayColors: false,
            callbacks: {
              label(ctx) {
                const item = history[ctx.dataIndex];
                if (!item || !item.has_data || item.sleep_min === null) {
                  return "データなし";
                }
                const mid = item.midpoint ? `｜中央 ${item.midpoint}` : "";
                return `${formatDurationJa(item.sleep_min)}（達成率 ${item.achievement_pct}%${mid}）`;
              },
            },
          },
        },
        scales: {
          x: {
            grid: { display: false },
            border: { display: false },
            ticks: {
              color: "#9aa7bd",
              font: { size: 10.5 },
            },
          },
          y: {
            beginAtZero: true,
            suggestedMax: yMax,
            border: { display: false },
            grid: {
              color: "rgba(255, 255, 255, 0.06)",
            },
            ticks: {
              stepSize: 2,
              color: "#6e7d96",
              font: { size: 10.5 },
              callback: (val) => `${val}h`,
            },
          },
        },
      },
      plugins: [targetLinePlugin],
    });
  }

  function renderDashboard(data) {
    currentData = data;
    renderHero(data);
    renderLatestSummary(data);
    renderRhythm(data);
    renderTimelineAndAdvice(data);
    renderStages(data);
    renderChart(data);
    const slotLabel = data.update_slot_label ? `（${data.update_slot_label}更新）` : "";
    $("footer-updated").textContent = `最終更新: ${formatTimestampJa(
      data.generated_at,
      data.timezone || "Asia/Tokyo"
    )}${slotLabel}`;
  }

  async function loadDashboardData() {
    const refreshBtn = $("btn-refresh");
    refreshBtn.classList.add("spinning");
    try {
      const res = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: "no-store" });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const data = await res.json();
      renderDashboard(data);
    } catch (err) {
      $("status-comment").textContent = `データの読み込みに失敗しました（${err.message}）。`;
    } finally {
      window.setTimeout(() => refreshBtn.classList.remove("spinning"), 350);
    }
  }

  /* ---------------- Web Push Management ---------------- */

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = window.atob(base64);
    const output = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; i++) {
      output[i] = rawData.charCodeAt(i);
    }
    return output;
  }

  function showPushFeedback(message, type = "info") {
    const el = $("push-feedback");
    el.textContent = message;
    el.className = "push-feedback";
    if (type === "error") el.classList.add("is-error");
    if (type === "success") el.classList.add("is-success");
  }

  function setPushBadge(label, stateClass = "") {
    const badge = $("push-status-badge");
    badge.textContent = label;
    badge.className = "push-badge";
    if (stateClass) badge.classList.add(stateClass);
  }

  function displaySubscription(subscription) {
    const box = $("subscription-box");
    const textarea = $("subscription-json");
    if (!subscription) {
      box.classList.add("hidden");
      textarea.value = "";
      return;
    }
    textarea.value = JSON.stringify(subscription.toJSON());
    box.classList.remove("hidden");
  }

  async function fetchVapidPublicKey() {
    const res = await fetch(`${VAPID_KEY_URL}?t=${Date.now()}`, { cache: "no-store" });
    if (!res.ok) {
      throw new Error("docs/vapid-public-key.txt が見つかりません。");
    }
    const key = (await res.text()).trim();
    if (!key || key.includes("REPLACE_WITH")) {
      throw new Error(
        "VAPID公開鍵が未設定です。READMEの手順で scripts/generate_vapid.py を実行し、docs/vapid-public-key.txt を更新してください。"
      );
    }
    return key;
  }

  async function initServiceWorkerAndPush() {
    const supported =
      "serviceWorker" in navigator &&
      "PushManager" in window &&
      "Notification" in window;

    if (!supported) {
      setPushBadge("非対応", "is-blocked");
      $("btn-enable-push").disabled = true;
      $("btn-test-push").disabled = true;
      showPushFeedback(
        "このブラウザ環境では Web Push 通知に対応していません。Android Chrome（HTTPS / ホーム画面に追加）で開いてください。",
        "error"
      );
      return;
    }

    try {
      swRegistration = await navigator.serviceWorker.register("./sw.js", { scope: "./" });
      await navigator.serviceWorker.ready;
    } catch (err) {
      setPushBadge("SW未登録", "is-blocked");
      showPushFeedback(`Service Worker の登録に失敗しました: ${err.message}`, "error");
      return;
    }

    await refreshPushStatus();
  }

  async function refreshPushStatus() {
    if (!swRegistration) return;

    if (Notification.permission === "denied") {
      setPushBadge("ブロック中", "is-blocked");
      displaySubscription(null);
      return;
    }

    try {
      const existing = await swRegistration.pushManager.getSubscription();
      if (existing) {
        setPushBadge("購読済み", "is-active");
        $("btn-enable-push").textContent = "購読情報を再取得";
        displaySubscription(existing);
      } else {
        setPushBadge("未設定");
        $("btn-enable-push").textContent = "通知をONにする";
        displaySubscription(null);
      }
    } catch {
      setPushBadge("未設定");
    }
  }

  async function handleEnablePush() {
    if (!swRegistration) {
      showPushFeedback("Service Worker が準備できていません。ページを再読み込みしてください。", "error");
      return;
    }

    try {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        setPushBadge(permission === "denied" ? "ブロック中" : "未許可", "is-blocked");
        showPushFeedback(
          "通知が許可されませんでした。ブラウザのサイト設定から通知を許可してください。",
          "error"
        );
        return;
      }

      const existing = await swRegistration.pushManager.getSubscription();
      if (existing) {
        displaySubscription(existing);
        setPushBadge("購読済み", "is-active");
        showPushFeedback(
          "この端末はすでに購読済みです。下の JSON を GitHub Secrets（PUSH_SUBSCRIPTION_JSON）に登録してください。",
          "success"
        );
        return;
      }

      const vapidPublicKey = await fetchVapidPublicKey();
      const subscription = await swRegistration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidPublicKey),
      });

      displaySubscription(subscription);
      setPushBadge("購読済み", "is-active");
      $("btn-enable-push").textContent = "購読情報を再取得";
      showPushFeedback(
        "Web Push 購読が完了しました！「JSONをコピー」を押して GitHub Secrets の PUSH_SUBSCRIPTION_JSON に登録してください。",
        "success"
      );
    } catch (err) {
      showPushFeedback(`通知の登録に失敗しました: ${err.message}`, "error");
    }
  }

  async function handleDisablePush() {
    if (!swRegistration) return;
    try {
      const existing = await swRegistration.pushManager.getSubscription();
      if (existing) {
        await existing.unsubscribe();
      }
      displaySubscription(null);
      setPushBadge("未設定");
      $("btn-enable-push").textContent = "通知をONにする";
      showPushFeedback("この端末の通知購読を解除しました。", "info");
    } catch (err) {
      showPushFeedback(`購読の解除に失敗しました: ${err.message}`, "error");
    }
  }

  async function handleTestNotification() {
    if (!("Notification" in window)) {
      showPushFeedback("このブラウザでは通知を表示できません。", "error");
      return;
    }

    let permission = Notification.permission;
    if (permission === "default") {
      permission = await Notification.requestPermission();
    }
    if (permission !== "granted") {
      showPushFeedback("テスト通知を表示するには、ブラウザの通知許可が必要です。", "error");
      return;
    }

    const preview = (currentData && currentData.notification_preview) || {
      title: "🌙 睡眠アドバイス（テスト通知）",
      body: "通知の表示テストです。タップするとダッシュボードを開きます。",
    };

    const options = {
      body: preview.body,
      icon: "./icon-192.png?v=3",
      badge: "./badge-96.png",
      tag: "sleep-advice-test",
      renotify: true,
      data: { url: "./" },
    };

    try {
      if (swRegistration && typeof swRegistration.showNotification === "function") {
        await swRegistration.showNotification(preview.title, options);
      } else {
        new Notification(preview.title, options);
      }
      showPushFeedback("ローカルテスト通知を送信しました。", "success");
    } catch (err) {
      showPushFeedback(`テスト通知の表示に失敗しました: ${err.message}`, "error");
    }
  }

  async function handleCopyJson() {
    const textarea = $("subscription-json");
    const copyBtn = $("btn-copy-json");
    if (!textarea.value) return;

    try {
      await navigator.clipboard.writeText(textarea.value);
    } catch {
      textarea.select();
      document.execCommand("copy");
    }

    const orig = copyBtn.textContent;
    copyBtn.textContent = "コピーしました ✓";
    window.setTimeout(() => {
      copyBtn.textContent = orig;
    }, 2000);
  }

  document.addEventListener("DOMContentLoaded", () => {
    applySeason(autoSeason, false);
    $("btn-refresh").addEventListener("click", loadDashboardData);
    const nemurinBtn = $("nemurin-btn");
    if (nemurinBtn) {
      nemurinBtn.addEventListener("click", handleNemurinPoke);
    }
    const seasonBadge = $("season-badge");
    if (seasonBadge) {
      seasonBadge.addEventListener("click", handleCycleSeason);
    }
    $("btn-enable-push").addEventListener("click", handleEnablePush);
    $("btn-disable-push").addEventListener("click", handleDisablePush);
    $("btn-test-push").addEventListener("click", handleTestNotification);
    $("btn-copy-json").addEventListener("click", handleCopyJson);

    loadDashboardData();
    initServiceWorkerAndPush();
  });
})();
