/* Shared helpers for every page. Plain JS, no build step. */
(function () {
  "use strict";

  var TOKEN_KEY = "invoicedrift.token";

  function getToken() {
    try { return localStorage.getItem(TOKEN_KEY); } catch (e) { return null; }
  }
  function setToken(t) {
    try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch (e) {}
  }

  /** fetch() wrapper for the JSON API. Throws Error(detail) with .status on failure. */
  async function api(path, opts) {
    opts = opts || {};
    var headers = {};
    var body = opts.body;
    if (body && !(body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    var token = getToken();
    if (token && opts.auth !== false) headers["Authorization"] = "Bearer " + token;
    var res = await fetch(path, { method: opts.method || (body ? "POST" : "GET"), headers: headers, body: body });
    var data = null;
    if (res.status !== 204) {
      try { data = await res.json(); } catch (e) { data = null; }
    }
    if (!res.ok) {
      if (res.status === 401 && opts.auth !== false) {
        setToken(null);
        location.href = "/signup.html?mode=signin&next=" + encodeURIComponent(location.pathname + location.search);
      }
      var err = new Error((data && data.detail) || ("Request failed (" + res.status + ")"));
      err.status = res.status;
      throw err;
    }
    return data;
  }

  var SYMBOLS = { USD: "$", CAD: "$", AUD: "$", NZD: "$", EUR: "€", GBP: "£" };

  /** Integer cents -> "$1,234.56". */
  function money(cents, currency) {
    if (cents === null || cents === undefined) return "—";
    currency = currency || "USD";
    var neg = cents < 0;
    cents = Math.abs(cents);
    var whole = Math.floor(cents / 100).toLocaleString("en-US");
    var frac = String(cents % 100).padStart(2, "0");
    var sym = SYMBOLS[currency];
    var s = (neg ? "-" : "") + (sym || "") + whole + "." + frac;
    return sym ? s : s + " " + currency;
  }

  /** Integer cents -> "$1,235" (rounded to whole units). */
  function moneyWhole(cents, currency) {
    currency = currency || "USD";
    var units = Math.round(Math.abs(cents) / 100).toLocaleString("en-US");
    var sym = SYMBOLS[currency];
    var s = (cents < 0 ? "-" : "") + (sym || "") + units;
    return sym ? s : s + " " + currency;
  }

  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function param(name) { return new URLSearchParams(location.search).get(name); }
  function $(sel, root) { return (root || document).querySelector(sel); }

  function notice(el, msg, isError) {
    if (!el) return;
    el.className = "alert " + (isError ? "alert--error" : "alert--info");
    el.setAttribute("role", isError ? "alert" : "status");
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  /** Product name, filled into each page's <meta name="application-name"> by the server. */
  function brandName() {
    var m = document.querySelector('meta[name="application-name"]');
    return (m && m.content) || "";
  }

  var FLAG_LABELS = {
    ghost_charge: "Ghost charge",
    price_increase: "Price increase",
    seat_jump: "Seat-count change",
    duplicate_charge: "Duplicate charge",
    new_item: "New item",
    renewal_upcoming: "Upcoming renewal",
    above_agreed_price: "Above agreed price",
    more_than_ordered: "More than ordered",
    not_on_agreement: "Not on the agreement",
    over_agreed_total: "Over the agreed total"
  };

  var NAV = [
    ["/dashboard.html", "Dashboard"],
    ["/items.html", "Items"],
    ["/agreements.html", "Agreed prices"],
    ["/invoices.html", "Invoices"],
    ["/digests.html", "Digests"]
  ];

  /** Render the signed-in header. Returns the /api/me payload. */
  async function renderShell(opts) {
    opts = opts || {};
    if (!getToken()) {
      location.href = "/signup.html?mode=signin&next=" + encodeURIComponent(location.pathname + location.search);
      return null;
    }
    var me = await api("/api/me");
    var links = NAV.slice();
    if (me.is_admin) links.push(["/admin-review.html", "Review"]);
    var nav = links.map(function (l) {
      var current = location.pathname === l[0] ? ' aria-current="page"' : "";
      return '<a class="nav__link" href="' + l[0] + '"' + current + ">" + l[1] + "</a>";
    }).join("");
    var header = document.createElement("header");
    header.className = "site-header";
    header.innerHTML =
      '<div class="container site-header__inner">' +
      '<a class="brand" href="/dashboard.html"><span class="brand__name">' + esc(brandName()) + '</span></a>' +
      '<nav class="nav" aria-label="Main"><span class="navlinks">' + nav + "</span>" +
      '<span class="site-header__user"><span class="small">' + esc(me.email) + '</span>' +
      '<button class="btn--secondary btn--sm" id="signout">Sign out</button></span></nav></div>';
    var skip = $(".skip-link");
    if (skip) skip.after(header); else document.body.prepend(header);
    var main = $("main");
    if (main && !$(".site-footer")) {
      var footer = document.createElement("footer");
      footer.className = "site-footer";
      footer.innerHTML =
        '<div class="container site-footer__inner"><span class="brand__name">' + esc(brandName()) + "</span>" +
        '<nav class="footer-nav" aria-label="Footer"><a href="/privacy.html">Privacy</a>' +
        '<a href="/terms.html">Terms</a></nav></div>';
      main.after(footer);
    }
    $("#signout").addEventListener("click", function () { setToken(null); location.href = "/"; });
    if (opts.requirePaid && !(me.subscription_status === "active" || me.subscription_status === "trialing")) {
      location.href = "/dashboard.html";
      return null;
    }
    return me;
  }

  /** Remember ?seg=... (marketing segment) so signup / audit can pass it as `industry`. */
  (function rememberSegment() {
    var seg = param("seg");
    if (seg) { try { sessionStorage.setItem("invoicedrift.seg", seg); } catch (e) {} }
  })();
  function segment() {
    var seg = param("seg");
    if (seg) return seg;
    try { return sessionStorage.getItem("invoicedrift.seg"); } catch (e) { return null; }
  }

  /* Billing intervals: stored values -> the customer-facing override choices. */
  var STORED_TO_CHOICE = {
    month: "monthly", unknown: "monthly", quarter: "quarterly",
    year: "yearly", custom: "custom", one_time: "one_time"
  };
  var INTERVAL_CHOICES = [
    ["monthly", "Monthly"], ["quarterly", "Quarterly"], ["yearly", "Yearly"],
    ["one_time", "One-time"], ["custom", "Custom…"]
  ];

  /** <select> for an item's billing interval. "unknown" shows as monthly (that's how it's counted). */
  function intervalSelect(stored, months) {
    var current = STORED_TO_CHOICE[stored] || "monthly";
    return '<select class="interval select--sm" aria-label="Billing interval">' +
      INTERVAL_CHOICES.map(function (c) {
        var label = c[0] === "custom" && current === "custom" && months ? "Every " + months + " months" : c[1];
        if (c[0] === "monthly" && stored === "unknown") label = "Monthly (assumed)";
        return '<option value="' + c[0] + '"' + (c[0] === current ? " selected" : "") + ">" + label + "</option>";
      }).join("") + "</select>";
  }

  /** Turn a picked choice into an API body; asks for the length when "custom". null = cancelled. */
  async function intervalBody(choice, months) {
    if (choice !== "custom") return { billing_interval: choice };
    var n = await ask({
      title: "How often is this billed?", text: "Enter the number of months between bills, from 1 to 120.",
      value: months || 6, ok: "Save"
    });
    if (n === null) return null;
    n = parseInt(n, 10);
    if (!(n >= 1 && n <= 120)) { notice($("#msg"), "Enter a whole number of months from 1 to 120.", true); return null; }
    return { billing_interval: "custom", interval_months: n };
  }

  /** Question box in the site's own look (instead of prompt / confirm).
   *  {title, text, value, ok, danger} -> the typed text (or true when there's no value), or null if cancelled. */
  function ask(o) {
    return new Promise(function (done) {
      var d = document.createElement("dialog");
      d.className = "dialog";
      d.setAttribute("aria-labelledby", "ask-title");
      d.innerHTML = '<form method="dialog"><h2 class="dialog__title" id="ask-title">' + esc(o.title) + "</h2>" +
        (o.text ? "<p>" + esc(o.text) + "</p>" : "") +
        (o.value !== undefined ? '<input type="text" aria-labelledby="ask-title" value="' + esc(o.value) + '">' : "") +
        '<div class="row dialog__actions"><button value="ok"' + (o.danger ? ' class="btn--danger"' : "") + ">" + esc(o.ok || "OK") + "</button>" +
        '<button type="button" class="btn--secondary" data-no>Cancel</button></div></form>';
      document.body.appendChild(d);
      var input = $("input", d);
      $("[data-no]", d).addEventListener("click", function () { d.close(""); });
      d.addEventListener("close", function () {
        done(d.returnValue === "ok" ? (input ? input.value : true) : null);
        d.remove();
      });
      d.showModal();
      if (input) input.select();
    });
  }

  /** On phones each table row becomes a labelled list (styles.css); the labels are the column
   *  headings. The table's data-lead is the column that heads each row (0 if left out). */
  function labelTables() {
    document.querySelectorAll("table.table").forEach(function (t) {
      if (!t.tHead) return;
      var heads = [].map.call(t.tHead.rows[0].cells, function (c) { return c.textContent.trim(); });
      [].forEach.call(t.tBodies[0].rows, function (r) {
        [].forEach.call(r.cells, function (c, i) {
          if (c.colSpan > 1 || !heads[i] || heads[i] === "Remove" || c.hasAttribute("data-label")) return;
          c.setAttribute("data-label", heads[i]);
          if (i === Number(t.dataset.lead || 0) && !c.querySelector("input")) c.classList.add("lead");
        });
      });
    });
  }
  new MutationObserver(labelTables).observe(document.documentElement, { childList: true, subtree: true });

  window.ID = {
    api: api, ask: ask, money: money, moneyWhole: moneyWhole, esc: esc, param: param, $: $,
    notice: notice, getToken: getToken, setToken: setToken, renderShell: renderShell,
    segment: segment, FLAG_LABELS: FLAG_LABELS, intervalSelect: intervalSelect,
    intervalBody: intervalBody
  };
})();
