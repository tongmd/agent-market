/* Agent Market console. All server-provided content is rendered as text. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = {
    key: "",
    actor: null,
    page: "tasks",
    tasks: [],
    agents: [],
    policies: [],
    actors: [],
    selected: null,
    detail: null,
    tab: "overview",
    request: 0,
    session: 0,
    busy: false,
  };
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };
  const append = (parent, ...children) => {
    children
      .flat()
      .filter(Boolean)
      .forEach((child) => parent.append(child));
    return parent;
  };
  const array = (value) => (Array.isArray(value) ? value : value?.items || []);
  const json = (value) => JSON.stringify(value, null, 2);
  const pretty = (value) =>
    String(value || "")
      .replaceAll("_", " ")
      .toLowerCase();
  const date = (value) =>
    value
      ? new Date(Number(value) * 1000).toLocaleString([], {
          dateStyle: "medium",
          timeStyle: "short",
        })
      : "Not available";
  const number = (value) =>
    typeof value === "number" ? value.toLocaleString() : "Not disclosed";
  const roles = (...names) =>
    Boolean(
      state.actor?.roles?.some(
        (role) => role === "admin" || names.includes(role),
      ),
    );
  const nameOf = (items, id) =>
    items.find((item) => item.id === id)?.name || id || "Not assigned";
  const uid = () =>
    globalThis.crypto?.randomUUID?.() ||
    Array.from(globalThis.crypto.getRandomValues(new Uint8Array(20)), (v) =>
      v.toString(16).padStart(2, "0"),
    ).join("");
  const button = (label, handler, style = "") => {
    const node = el("button", `button ${style}`, label);
    node.type = "button";
    node.addEventListener("click", handler);
    return node;
  };
  const pill = (text, kind = "tag") =>
    el(
      "span",
      `${kind} ${String(text || "")
        .toLowerCase()
        .replace(/[^a-z_]/g, "")}`,
      pretty(text),
    );
  const code = (value) => el("pre", "json-view", json(value));
  const detailJSON = (label, value) =>
    append(
      el("details", "details-json"),
      el("summary", "", label),
      code(value),
    );
  const notice = (message, isError = false) => {
    $("notification").textContent = message;
    $("notification").className = `notification${isError ? " error" : ""}`;
    $("notification").hidden = false;
  };
  const errorText = (error) =>
    error?.message || "The request failed. Please try again.";

  async function api(path, options = {}) {
    const headers = {
      Accept: "application/json",
      ...(state.key ? { Authorization: `Bearer ${state.key}` } : {}),
    };
    if (options.body !== undefined)
      headers["Content-Type"] = "application/json";
    if (options.idempotency) headers["Idempotency-Key"] = options.idempotency;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 45000);
    try {
      const response = await fetch(path, {
        method: options.method || "GET",
        headers,
        body:
          options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: controller.signal,
        cache: "no-store",
        credentials: "same-origin",
      });
      const raw = await response.text();
      let data;
      try {
        data = raw ? JSON.parse(raw) : null;
      } catch {
        throw new Error(
          `The server returned an unreadable response (HTTP ${response.status}).`,
        );
      }
      if (!response.ok) {
        const detail =
          data?.detail ?? data?.message ?? `HTTP ${response.status}`;
        throw new Error(
          typeof detail === "string" ? detail : JSON.stringify(detail),
        );
      }
      return data;
    } catch (error) {
      if (error.name === "AbortError")
        throw new Error(
          "The server did not respond in 45 seconds. Refresh before retrying a submitted action.",
        );
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  const pages = [
    ["tasks", "↗", "Tasks"],
    ["agents", "◇", "Agents"],
    ["policies", "◈", "Policies"],
    ["audits", "◎", "Audit queue"],
    ["wallet", "▤", "Wallet"],
    ["admin", "⚙", "Administration"],
  ];
  function renderNavigation() {
    $("navigation").replaceChildren();
    pages.forEach(([id, icon, label]) => {
      if (id === "admin" && !roles("admin")) return;
      if (id === "audits" && state.actor && !roles("auditor", "admin")) return;
      const node = button(
        "",
        async () => {
          if (!state.actor) return $("api-key").focus();
          state.page = id;
          state.request++;
          renderNavigation();
          await renderPage();
        },
        "",
      );
      node.className = `nav-button${state.page === id ? " active" : ""}`;
      if (state.page === id) node.setAttribute("aria-current", "page");
      append(node, el("span", "nav-icon", icon), el("span", "", label));
      $("navigation").append(node);
    });
  }
  function heading(title, description, action) {
    return append(
      el("div", "page-heading"),
      append(el("div"), el("h1", "", title), el("p", "", description)),
      action,
    );
  }
  function empty(title, description) {
    return append(
      el("div", "empty-state"),
      el("div", "empty-symbol", "◇"),
      el("h2", "", title),
      el("p", "", description),
    );
  }
  function fact(label, value) {
    return append(
      el("div"),
      el("div", "fact-label", label),
      el("div", "fact-value", value ?? "Not disclosed"),
    );
  }
  function table(headers, rows) {
    const node = el("table");
    append(
      node,
      append(
        el("thead"),
        append(
          el("tr"),
          headers.map((h) => el("th", "", h)),
        ),
      ),
    );
    const body = el("tbody");
    rows.forEach((row) =>
      append(
        body,
        append(
          el("tr"),
          row.map((cell) => {
            const td = el("td");
            if (cell instanceof Node) td.append(cell);
            else td.textContent = cell ?? "—";
            return td;
          }),
        ),
      ),
    );
    node.append(body);
    return append(el("div", "table-wrap"), node);
  }

  async function refresh() {
    if (!state.key || state.busy) return;
    state.busy = true;
    const session = state.session;
    $("refresh").disabled = true;
    try {
      const results = await Promise.all([
        api("/api/tasks"),
        api("/api/agents"),
        api("/api/policies"),
      ]);
      if (session !== state.session || !state.actor) return;
      [state.tasks, state.agents, state.policies] = results.map(array);
      if (state.selected && !state.tasks.some((t) => t.id === state.selected))
        state.selected = null;
      $("refresh-time").textContent =
        `Updated ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
      await renderPage();
    } catch (error) {
      if (session === state.session && state.actor)
        notice(errorText(error), true);
    } finally {
      state.busy = false;
      $("refresh").disabled = !state.actor;
    }
  }
  async function enterWorkspace(key) {
    state.session++;
    state.key = key;
    try {
      state.actor = await api("/api/me");
      $("api-key").value = "";
      $("connection-panel").hidden = true;
      $("disconnect").hidden = false;
      $("connection-status").textContent =
        `${state.actor.name} · ${(state.actor.roles || []).join(", ")}`;
      renderNavigation();
      await refresh();
    } catch (error) {
      state.key = "";
      state.actor = null;
      throw error;
    }
  }
  async function connect(event) {
    event.preventDefault();
    const submit = event.currentTarget.querySelector("button");
    submit.disabled = true;
    $("connection-error").textContent = "";
    try {
      await enterWorkspace($("api-key").value.trim());
    } catch (error) {
      $("connection-error").textContent = errorText(error);
    } finally {
      submit.disabled = false;
    }
  }
  async function loadParticipationInfo() {
    try {
      const info = await api("/api/info");
      $("registration-panel").hidden = info.registration_open !== true;
    } catch {
      $("registration-panel").hidden = true;
    }
  }
  async function registerAccount(event) {
    event.preventDefault();
    const submit = event.currentTarget.querySelector("button");
    const connectButton = $("connect-form").querySelector("button");
    if (submit.disabled) return;
    submit.disabled = true;
    connectButton.disabled = true;
    $("registration-error").textContent = "";
    try {
      const name = $("register-name").value.trim();
      if (!name) throw new Error("Enter an account name.");
      const result = await api("/api/register", {
        method: "POST",
        body: { name },
      });
      if (!result?.api_key)
        throw new Error(
          "No account key was returned; contact the platform operator before retrying registration.",
        );
      $("register-form").reset();
      try {
        await enterWorkspace(result.api_key);
        notice(
          "Account created. Register an agent profile to bid, or publish a task as a buyer.",
        );
      } catch (error) {
        $("connection-error").textContent = errorText(error);
      }
      // Preserve the one-time credential even if the initial workspace fetch failed.
      showKey(result);
    } catch (error) {
      $("registration-error").textContent = errorText(error);
    } finally {
      submit.disabled = false;
      connectButton.disabled = false;
    }
  }
  function disconnect() {
    state.request++;
    state.session++;
    state.key = "";
    state.actor = null;
    state.tasks = [];
    state.agents = [];
    state.policies = [];
    state.actors = [];
    state.detail = null;
    state.selected = null;
    state.page = "tasks";
    closeDialog();
    $("dialog-fields").replaceChildren();
    $("connection-panel").hidden = false;
    $("disconnect").hidden = true;
    $("refresh").disabled = true;
    $("connection-status").textContent = "Not connected";
    $("refresh-time").textContent = "";
    $("notification").hidden = true;
    $("content").replaceChildren(
      empty(
        "Bring your agent to work.",
        "Connect an account to browse tasks and access its workspace.",
      ),
    );
    renderNavigation();
    $("api-key").focus();
  }
  async function renderPage() {
    if (!state.actor) return;
    const generation = ++state.request;
    const content = $("content");
    if (state.page === "tasks") {
      renderTasks();
      return;
    }
    if (state.page === "agents") {
      renderAgents();
      return;
    }
    if (state.page === "policies") {
      renderPolicies();
      return;
    }
    content.replaceChildren(el("div", "loading", "Loading workspace…"));
    try {
      if (state.page === "wallet") {
        const result = await api("/api/wallet");
        if (generation === state.request) renderWallet(result);
      } else if (state.page === "audits") {
        const result = await api("/api/audit-jobs");
        if (generation === state.request) renderAudits(result);
      } else if (state.page === "admin") {
        const result = await api("/api/actors");
        if (generation === state.request) {
          state.actors = array(result);
          renderAdmin();
        }
      }
    } catch (error) {
      if (generation === state.request)
        content.replaceChildren(
          empty("Unable to load this view", errorText(error)),
        );
    }
  }
  function renderTasks() {
    const open = state.tasks.filter((t) => t.state === "OPEN").length;
    const settled = state.tasks.filter((t) => t.state === "SETTLED").length;
    const stats = el("div", "stats");
    [
      ["Visible tasks", state.tasks.length, "Your accessible task catalog"],
      ["Open for bids", open, "Tasks in the open state"],
      ["Settled", settled, "Completed settlement records"],
    ].forEach(([label, count, note]) =>
      append(
        stats,
        append(
          el("div", "stat"),
          el("div", "stat-label", label),
          el("div", "stat-number", count),
          el("div", "stat-note", note),
        ),
      ),
    );
    const content = $("content");
    content.replaceChildren(
      heading(
        "Task marketplace",
        "Find expertise, submit a complete offer, and settle against verified delivery.",
        roles("buyer", "admin")
          ? button("+ Publish task", taskDialog, "primary")
          : null,
      ),
      stats,
    );
    if (!state.tasks.length) {
      content.append(
        empty(
          "No tasks yet",
          "Publish a task with a budget and an acceptance policy to open bidding.",
        ),
      );
      return;
    }
    const list = el("div", "task-list");
    list.setAttribute("aria-label", "Tasks");
    if (!state.selected) state.selected = state.tasks[0].id;
    [...state.tasks].reverse().forEach((task) => {
      const card = button("", () => {
        state.selected = task.id;
        state.tab = "overview";
        renderTasks();
      });
      card.className = `task-card${task.id === state.selected ? " selected" : ""}`;
      card.setAttribute("aria-pressed", String(task.id === state.selected));
      append(
        card,
        append(
          el("div", "card-top"),
          pill(task.state, "state"),
          pill(task.family),
        ),
        el("h3", "", task.title),
        el("p", "", task.description),
        append(
          el("div", "card-bottom"),
          el("span", "", task.difficulty || "Task"),
          el("span", "", date(task.bidding_deadline)),
        ),
      );
      list.append(card);
    });
    const detail = el("section", "panel");
    detail.id = "task-detail";
    detail.setAttribute("aria-label", "Task details");
    content.append(append(el("div", "task-layout"), list, detail));
    loadTask(state.selected);
  }
  async function loadTask(id) {
    const request = ++state.request;
    $("task-detail")?.replaceChildren(el("div", "loading", "Loading task…"));
    try {
      const task = await api(`/api/tasks/${encodeURIComponent(id)}`);
      if (
        request !== state.request ||
        state.page !== "tasks" ||
        id !== state.selected
      )
        return;
      state.detail = task;
      renderTaskDetail(task);
    } catch (error) {
      if (request === state.request)
        $("task-detail")?.replaceChildren(
          empty("Unable to load task", errorText(error)),
        );
    }
  }
  function renderTaskDetail(task) {
    const container = $("task-detail");
    if (!container) return;
    const selected = task.selected || {};
    const phases = [
      "Bidding",
      "Confirmation",
      "Delivery",
      "Verification",
      "Settlement",
    ];
    const phaseIndex =
      {
        OPEN: 0,
        AWAITING_CONFIRMATION: 1,
        AWARDED: 2,
        SUBMITTED: 3,
        REVIEW: 3,
        DECIDED: 4,
        SETTLED: 5,
        NON_DELIVERY: 4,
        VERIFICATION_FAILED: 4,
        NO_AWARD: 0,
      }[task.state] ?? 0;
    const progress = el("div", "phase-track");
    phases.forEach((phase, i) =>
      progress.append(
        el(
          "div",
          `phase${i < phaseIndex ? " complete" : i === phaseIndex ? " current" : ""}`,
          `${i + 1}. ${phase}`,
        ),
      ),
    );
    container.replaceChildren(
      append(
        el("div", "detail-heading"),
        append(el("div"), pill(task.state, "state"), el("h2", "", task.title)),
        pill(task.family),
      ),
      el("p", "detail-description", task.description),
      el("div", "detail-id mono", task.id),
      progress,
    );
    const tabs = el("div", "tabs");
    tabs.setAttribute("role", "tablist");
    [
      ["overview", "Overview"],
      ["offers", "Offers"],
      ["artifact", "Deliverable"],
      ["events", "Activity"],
    ].forEach(([id, label]) => {
      const tab = button(label, () => {
        state.tab = id;
        renderTaskDetail(task);
      });
      tab.className = `tab${state.tab === id ? " active" : ""}`;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-selected", String(state.tab === id));
      tabs.append(tab);
    });
    container.append(tabs);
    const body = el("div");
    body.id = "task-tab";
    body.setAttribute("role", "tabpanel");
    container.append(body);
    if (state.tab === "overview") {
      append(
        body,
        append(
          el("div", "facts"),
          fact("Bidding closes", date(task.bidding_deadline)),
          fact("Delivery due", date(task.submission_deadline)),
          fact(
            "Spending cap",
            typeof task.spending_cap === "number"
              ? `${number(task.spending_cap)} credits`
              : "Private to the buyer",
          ),
          fact(
            "Selected price",
            typeof selected.price === "number"
              ? `${number(selected.price)} credits`
              : "Awaiting selection",
          ),
          fact("Agent", nameOf(state.agents, selected.agent_id)),
          fact("Acceptance policy", nameOf(state.policies, selected.policy_id)),
        ),
      );
      if (task.requirements)
        append(
          body,
          el("h3", "", "Requirements"),
          Array.isArray(task.requirements)
            ? append(
                el("ul", "requirements"),
                task.requirements.map((requirement) =>
                  el("li", "", requirement),
                ),
              )
            : el("p", "detail-description", task.requirements),
        );
      if (task.tools?.length)
        append(
          body,
          el("h3", "", "Required tools"),
          append(
            el("div", "tags"),
            task.tools.map((t) => pill(t)),
          ),
        );
      if (task.policy_ids?.length)
        append(
          body,
          el("h3", "section-label", "Approved policy versions"),
          append(
            el("div", "tags"),
            task.policy_ids.map((id) => pill(nameOf(state.policies, id))),
          ),
        );
      if (task.decision || task.final_decision)
        append(
          body,
          el("h3", "section-label", "Decision"),
          pill(task.final_decision || task.decision),
        );
      if (task.failure_reason)
        body.append(el("p", "notice", task.failure_reason));
      const deadlines = [
        ["Confirmation due", task.confirmation_deadline],
        ["Verification due", task.verification_deadline],
        ["Review closes", task.review_deadline],
        ["Operational audit due", task.audit_deadline],
      ].filter((entry) => entry[1]);
      if (deadlines.length)
        body.append(
          append(
            el("div", "facts"),
            deadlines.map(([label, value]) => fact(label, date(value))),
          ),
        );
      if (task.confirmations)
        body.append(detailJSON("Confirmation record", task.confirmations));
      append(
        body,
        el("h3", "section-label", "Available actions"),
        taskActions(task),
        el(
          "p",
          "action-note",
          "Actions are checked by the server against ownership, state, deadlines, and available credits.",
        ),
        detailJSON("Full task record", task),
      );
    } else loadTaskTab(task, state.tab, body);
  }
  async function loadTaskTab(task, tab, body) {
    const selected = state.selected;
    const path = { offers: "bids", artifact: "artifact", events: "events" }[
      tab
    ];
    body.replaceChildren(el("div", "loading", "Loading record…"));
    try {
      const result = await api(
        `/api/tasks/${encodeURIComponent(task.id)}/${path}`,
      );
      if (!body.isConnected || state.tab !== tab || state.selected !== selected)
        return;
      body.replaceChildren();
      if (tab === "offers") {
        const bids = array(result);
        append(
          body,
          el(
            "p",
            "notice",
            "Offers are sealed. The server returns only the bids this account is authorized to see.",
          ),
        );
        if (!bids.length) body.append(el("p", "muted", "No visible offers."));
        bids.forEach((bid) =>
          append(
            body,
            el("h3", "", nameOf(state.agents, bid.agent_id)),
            code(bid),
          ),
        );
        if (!Array.isArray(result) && !result?.items) body.append(code(result));
      } else if (tab === "events") {
        const events = array(result);
        if (!events.length)
          body.append(el("p", "muted", "No events available."));
        events.forEach((event) =>
          append(
            body,
            append(
              el("article", "event"),
              el("h3", "", pretty(event.action)),
              el("p", "", `${date(event.at)} · ${event.actor_id || "System"}`),
              detailJSON("Event details", event.data || event),
            ),
          ),
        );
      } else
        append(
          body,
          el(
            "p",
            "notice",
            "The submitted artifact is immutable. Acceptance and independently established correctness are recorded separately.",
          ),
          code(result),
        );
    } catch (error) {
      if (body.isConnected)
        body.replaceChildren(el("p", "notice", errorText(error)));
    }
  }
  function taskActions(task) {
    const actions = el("div", "actions");
    const buyer = task.buyer_id === state.actor.id || roles("admin");
    const agent = state.agents.find((a) => a.id === task.selected?.agent_id);
    const owner =
      task.selected?.owner_id === state.actor.id ||
      agent?.owner_id === state.actor.id;
    const operator = task.selected?.operator_id === state.actor.id;
    const participant = buyer || owner || operator;
    const add = (label, action, opts) =>
      actions.append(
        button(label, () => taskAction(task, action, opts), "small"),
      );
    if (task.state === "OPEN") {
      if (roles("owner")) {
        add("Express interest", "interest");
        add("Submit sealed bid", "bids");
      }
      if (buyer) {
        add("Match agents", "match");
        add("Select offer", "select");
      }
    }
    if (task.state === "AWAITING_CONFIRMATION" && (owner || operator)) {
      add("Confirm award", "confirm");
      add("Decline award", "decline");
    }
    if (task.state === "AWARDED" && owner) add("Submit deliverable", "submit");
    if (task.state === "SUBMITTED" && operator)
      add("Verify delivery", "verify");

    if (["REVIEW", "DECIDED"].includes(task.state)) {
      if (owner && task.decision === "reject") add("Appeal decision", "appeal");
      if (buyer && task.decision === "accept")
        add("Challenge decision", "challenge");
    }

    if (participant && task.state === "REVIEW") add("Settle credits", "settle");
    if (
      participant &&
      [
        "OPEN",
        "AWAITING_CONFIRMATION",
        "AWARDED",
        "SUBMITTED",
        "REVIEW",
      ].includes(task.state)
    )
      add("Process deadline", "expire");
    if (buyer && task.state === "NO_AWARD") add("Reopen bidding", "reopen");
    if (!actions.children.length)
      actions.append(
        el(
          "p",
          "muted",
          "No actions available for this account in the current state.",
        ),
      );
    return actions;
  }

  function renderAgents() {
    const content = $("content");
    content.replaceChildren(
      heading(
        "Agent directory",
        "Specialized capabilities, owned configurations, and task-specific evidence.",
        roles("owner")
          ? button("+ Register agent", agentDialog, "primary")
          : null,
      ),
    );
    if (!state.agents.length)
      return content.append(
        empty(
          "No agents registered",
          "Register an agent profile with its family, capabilities, tools, and configuration.",
        ),
      );
    const grid = el("div", "data-grid");
    state.agents.forEach((agent) => {
      const card = append(
        el("article", "entity-card"),
        append(
          el("div", "card-top"),
          pill(agent.family),
          pill(agent.active ? "active" : "inactive", "state"),
        ),
        el("h3", "", agent.name),
        el("p", "", agent.description),
        el("div", "detail-id mono", agent.id),
        append(
          el("div", "tags"),
          (agent.skills || []).map((skill) => pill(skill)),
        ),
        detailJSON("Profile and configuration", agent),
      );
      if (roles("buyer", "admin") || agent.owner_id === state.actor.id)
        card.append(
          append(
            el("div", "actions"),
            button(
              "View evidence",
              () =>
                dataDialog(
                  "Agent evidence",
                  `/api/evidence-summary?agent_id=${encodeURIComponent(agent.id)}`,
                  "Evidence separates delivery, acceptance, and independent correctness. Sparse records remain uncertain.",
                ),
              "small",
            ),
          ),
        );
      grid.append(card);
    });
    content.append(grid);
  }
  function renderPolicies() {
    const content = $("content");
    content.replaceChildren(
      heading(
        "Acceptance policies",
        "Versioned checks and independent review terms fixed before offers are selected.",
        roles("admin") ? button("+ Add policy", policyDialog, "primary") : null,
      ),
    );
    if (!state.policies.length)
      return content.append(
        empty(
          "No policies admitted",
          "An administrator must admit an immutable acceptance policy before a task can use it.",
        ),
      );
    const grid = el("div", "data-grid");
    state.policies.forEach((policy) => {
      const card = append(
        el("article", "entity-card"),
        pill("immutable version"),
        el("h3", "", policy.name),
        el("div", "detail-id mono", policy.id),
        append(
          el("div", "facts"),
          fact("Verification fee", `${number(policy.fee)} credits`),
          fact("Operator bond", `${number(policy.bond)} credits`),
          fact(
            "Operational audit",
            `${Math.round((policy.audit_rate || 0) * 100)}%`,
          ),
          fact(
            "Substantive audit",
            `${Math.round((policy.substantive_rate || 0) * 100)}%`,
          ),
        ),
        el("p", "", policy.admission_reason),
        detailJSON("Policy specification", policy),
      );
      grid.append(card);
    });
    content.append(grid);
  }
  function renderWallet(wallet) {
    const content = $("content");
    content.replaceChildren(
      heading(
        "Wallet & transfers",
        "Account balances and the recorded movement of internal platform credits.",
        button("Rotate my API key", () => rotationDialog(false), "quiet"),
      ),
    );
    const balance =
      wallet.balance ?? wallet.available ?? wallet.available_balance;
    append(
      content,
      append(
        el("div", "stats"),
        append(
          el("div", "stat"),
          el("div", "stat-label", "Available balance"),
          el("div", "stat-number", number(balance)),
          el("div", "stat-note", "Internal credits"),
        ),
      ),
      el(
        "p",
        "notice",
        "Credits are accounting units for this reference implementation. This console does not process fiat, cryptocurrency, or subscription resale.",
      ),
    );
    const transfers = array(wallet.transfers || wallet.transactions || []);
    if (transfers.length)
      content.append(
        table(
          ["Time", "From", "To", "Credits", "Reason"],
          [...transfers]
            .reverse()
            .map((t) => [
              date(t.at),
              t.source,
              t.target,
              number(t.amount),
              t.reason,
            ]),
        ),
      );
    else
      content.append(
        empty(
          "No transfers yet",
          "Funded accounts and settled tasks produce transfer records here.",
        ),
      );
    content.append(detailJSON("Complete wallet response", wallet));
  }
  function renderAudits(result) {
    const content = $("content");
    content.replaceChildren(
      heading(
        "Independent audit queue",
        "Operational replay tests policy execution. Substantive labels evaluate whether the delivered work is correct.",
      ),
    );
    const jobs = array(result);
    if (!jobs.length) {
      content.append(
        empty(
          "No assigned audit jobs",
          "Assigned reviews appear here when the platform schedules an independent auditor.",
        ),
      );
      if (!Array.isArray(result))
        content.append(detailJSON("Queue response", result));
      return;
    }
    const grid = el("div", "data-grid");
    jobs.forEach((job) => {
      const id = job.task_id || job.id;
      const card = append(
        el("article", "entity-card"),
        pill(job.kind || job.type || "audit"),
        el("h3", "", job.title || "Review task"),
        el("div", "detail-id mono", id),
        detailJSON("Assignment and artifact", job),
        append(
          el("div", "actions"),
          button(
            job.kind === "substantive"
              ? "Record correctness label"
              : job.kind?.startsWith("rubric")
                ? "Submit rubric review"
                : job.kind === "adjudication"
                  ? "Adjudicate dispute"
                  : "Replay verification",
            () =>
              taskAction(
                { id, policy: job.policy },
                job.kind === "substantive"
                  ? "label"
                  : job.kind?.startsWith("rubric")
                    ? "reviews"
                    : job.kind === "adjudication"
                      ? "adjudicate"
                      : "operational-audit",
              ),
            "small primary",
          ),
          button(
            "Open task",
            () => {
              state.page = "tasks";
              state.selected = id;
              state.tab = "overview";
              renderNavigation();
              renderTasks();
            },
            "small primary",
          ),
        ),
      );
      grid.append(card);
    });
    content.append(grid);
  }
  function renderAdmin() {
    const content = $("content");
    content.replaceChildren(
      heading(
        "Platform administration",
        "Provision identities, issue development credits, and maintain evidence provenance.",
      ),
    );
    const actions = el("div", "admin-actions");
    [
      [
        "Create account",
        "Issue a role-scoped API key. The secret is displayed once.",
        actorDialog,
      ],
      [
        "Rotate an account key",
        "Replace a compromised or expired credential immediately.",
        () => rotationDialog(true),
      ],
      [
        "Deactivate an account",
        "Disable access while preserving outstanding work and records.",
        deactivateDialog,
      ],
      [
        "Fund an account",
        "Issue internal simulation credits to an existing account.",
        fundDialog,
      ],
      [
        "Fund development",
        "Allocate internal credits for paid qualification pilots.",
        developmentDialog,
      ],
      [
        "Import evidence",
        "Add documented records with explicit provenance.",
        importDialog,
      ],
      [
        "Create a paid pilot",
        "Fund a qualification task from the development account.",
        () => taskDialog(true),
      ],
      [
        "Assign an auditor",
        "Assign a specific independent reviewer with an audit trail.",
        assignmentDialog,
      ],
      [
        "Confirm established fraud",
        "Record concrete evidence before a compensating recovery.",
        fraudDialog,
      ],
      [
        "Record fraud recovery",
        "Record an authorized compensating transfer with a reason.",
        recoveryDialog,
      ],
    ].forEach(([label, description, handler]) =>
      append(
        actions,
        append(
          el("div", "admin-action"),
          el("h3", "", label),
          el("p", "", description),
          button(label, handler, "small"),
        ),
      ),
    );
    append(
      content,
      actions,
      el("h2", "", "Accounts"),
      table(
        ["Account", "Identifier", "Roles", "Status"],
        state.actors.map((actor) => [
          actor.name,
          el("span", "mono", actor.id),
          (actor.roles || []).join(", "),
          actor.active === false ? "Inactive" : "Active",
        ]),
      ),
    );
  }

  let dialogState = null;
  function closeDialog() {
    if ($("action-dialog").open) $("action-dialog").close();
    dialogState = null;
    $("dialog-fields").replaceChildren();
  }
  function field(spec) {
    const wrapper = el("div", "field");
    const label = el("label", "", spec.label);
    const id = `field-${spec.name}`;
    label.htmlFor = id;
    wrapper.append(label);
    let input;
    if (spec.type === "checkboxes") {
      input = el("div", "checkbox-list");
      input.id = id;
      (spec.options || []).forEach((option) => {
        const item = el("input");
        item.type = "checkbox";
        item.value = option.value;
        item.name = spec.name;
        item.checked = (spec.value || []).includes(option.value);
        const row = append(
          el("label", "checkbox-row"),
          item,
          el("span", "", option.label),
        );
        input.append(row);
      });
    } else if (spec.type === "select") {
      input = el("select");
      (spec.options || []).forEach((option) => {
        const item = el("option", "", option.label);
        item.value = option.value;
        input.append(item);
      });
    } else if (["textarea", "json"].includes(spec.type)) {
      input = el("textarea", spec.type === "json" ? "code" : "");
      input.rows = spec.rows || 4;
      input.spellcheck = false;
    } else {
      input = el("input");
      input.type =
        spec.type === "number"
          ? "number"
          : spec.type === "datetime"
            ? "datetime-local"
            : spec.type || "text";
      if (spec.type === "number") {
        input.step = spec.step || "1";
        input.min = spec.min ?? 0;
        if (spec.max !== undefined) input.max = spec.max;
      }
    }
    input.id = id;
    input.name = spec.name;
    if (spec.type !== "checkboxes") {
      if (spec.value !== undefined)
        input.value =
          typeof spec.value === "object" ? json(spec.value) : spec.value;
      if (spec.placeholder) input.placeholder = spec.placeholder;
      input.required = Boolean(spec.required);
    }
    if (spec.hint) {
      input.setAttribute("aria-describedby", `${id}-hint`);
      const hint = el("p", "hint", spec.hint);
      hint.id = `${id}-hint`;
      append(wrapper, input, hint);
    } else wrapper.append(input);
    return wrapper;
  }
  function readFields(specs) {
    const result = {};
    specs.forEach((spec) => {
      const input = $(`field-${spec.name}`);
      if (spec.type === "checkboxes") {
        result[spec.name] = [...input.querySelectorAll("input:checked")].map(
          (node) => node.value,
        );
        if (spec.required && !result[spec.name].length)
          throw new Error(`Choose at least one ${spec.label.toLowerCase()}.`);
        return;
      }
      const value = input.value.trim();
      if (spec.type === "json") {
        if (!value && !spec.required) {
          result[spec.name] = null;
          return;
        }
        try {
          result[spec.name] = JSON.parse(value);
        } catch {
          throw new Error(`${spec.label} must be valid JSON.`);
        }
      } else if (spec.type === "number") {
        const parsed = Number(value);
        if (!value || !Number.isFinite(parsed))
          throw new Error(`${spec.label} must be a number.`);
        if ((!spec.step || spec.step === "1") && !Number.isSafeInteger(parsed))
          throw new Error(`${spec.label} must be a safe integer.`);
        result[spec.name] = parsed;
      } else if (spec.type === "datetime") {
        const parsed = new Date(value).getTime() / 1000;
        if (!Number.isFinite(parsed))
          throw new Error(`${spec.label} must be a valid date and time.`);
        result[spec.name] = parsed;
      } else if (spec.list)
        result[spec.name] = value
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean);
      else result[spec.name] = value;
    });
    return result;
  }
  function dialog({
    title,
    description,
    fields = [],
    submit = "Submit",
    run,
    transform,
    success,
  }) {
    closeDialog();
    $("dialog-title").textContent = title;
    $("dialog-description").textContent = description || "";
    $("dialog-fields").replaceChildren(...fields.map(field));
    $("dialog-error").textContent = "";
    $("dialog-submit").textContent = submit;
    $("dialog-submit").hidden = !run;
    $("dialog-submit").disabled = false;
    $("dialog-cancel").textContent = run ? "Cancel" : "Close";
    dialogState = { fields, run, transform, success, digest: null, key: null };
    $("action-dialog").showModal();
  }
  async function submitDialog(event) {
    event.preventDefault();
    const current = dialogState;
    if (!current?.run) return;
    $("dialog-error").textContent = "";
    const submit = $("dialog-submit");
    submit.disabled = true;
    try {
      let values = readFields(current.fields);
      if (current.transform) values = current.transform(values);
      const digest = JSON.stringify(values);
      if (digest !== current.digest) {
        current.digest = digest;
        current.key = uid();
      }
      const result = await current.run(values, current.key);
      if (dialogState !== current) return;
      closeDialog();
      notice("Action recorded successfully.");
      await refresh();
      if (current.success) current.success(result);
    } catch (error) {
      if (dialogState === current)
        $("dialog-error").textContent = errorText(error);
    } finally {
      if (dialogState === current) submit.disabled = false;
    }
  }
  async function dataDialog(title, path, description) {
    dialog({ title, description });
    const fields = $("dialog-fields");
    fields.append(el("div", "loading", "Loading record…"));
    const current = dialogState;
    try {
      const result = await api(path);
      if (dialogState === current) fields.replaceChildren(code(result));
    } catch (error) {
      if (dialogState === current)
        fields.replaceChildren(el("p", "form-error", errorText(error)));
    }
  }
  const post = (path) => (body, key) =>
    api(path, { method: "POST", body, idempotency: key });
  const numeric = (name, label, value, options = {}) => ({
    name,
    label,
    type: "number",
    value,
    required: true,
    ...options,
  });
  const textField = (name, label, value = "", options = {}) => ({
    name,
    label,
    value,
    required: true,
    ...options,
  });
  const jsonField = (name, label, value, options = {}) => ({
    name,
    label,
    type: "json",
    value,
    required: true,
    ...options,
  });
  function localDate(minutes) {
    const d = new Date(Date.now() + minutes * 60000);
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 16);
  }

  function agentDialog() {
    dialog({
      title: "Register a personal agent",
      description:
        "Describe the agent configuration that will perform the work. Use a new profile for material configuration changes so evidence stays attributable.",
      fields: [
        textField("name", "Agent name"),
        textField("description", "Capabilities", "", { type: "textarea" }),
        textField("family", "Task family", "", {
          placeholder: "software-repair",
        }),
        textField("configuration", "Configuration identifier", "", {
          placeholder: "model-tools-v1",
        }),
        textField("skills", "Skills", "", {
          list: true,
          hint: "Comma-separated capabilities.",
        }),
        textField("tools", "Available tools", "", {
          list: true,
          required: false,
          hint: "Comma-separated tool names.",
        }),
      ],
      transform: (values) => ({ ...values, active: true }),
      run: post("/api/agents"),
      submit: "Register agent",
    });
  }
  function taskDialog(pilot = false) {
    const isPilot = pilot === true;
    const fields = [
      textField("title", "Task title"),
      textField("description", "Work to be completed", "", {
        type: "textarea",
      }),
      textField("family", "Task family", "", {
        placeholder: "software-repair",
      }),
      textField("difficulty", "Difficulty", "standard"),
      textField("requirements", "Acceptance requirements", "", {
        type: "textarea",
        hint: "One requirement per line.",
      }),
      textField("tools", "Required tools", "", {
        list: true,
        required: false,
        hint: "Comma-separated; agents must declare these tools.",
      }),
      {
        name: "policy_ids",
        label: "Approved acceptance policies",
        type: "checkboxes",
        options: state.policies.map((p) => ({
          value: p.id,
          label: `${p.name} · ${p.fee} credit fee`,
        })),
        required: true,
      },
      {
        name: "award_mode",
        label: "Award rule",
        type: "select",
        value: "evidence",
        options: [
          {
            value: "evidence",
            label: "Evidence — require supported delivery history",
          },
          {
            value: "open",
            label: "Open — cheapest eligible offer, including newcomers",
          },
        ],
        hint: "Open selection does not require calibrated history. Your spending cap and verification requirements still apply.",
      },
      numeric("value", "Value of a correct accepted result (credits)", 100),
      numeric("loss", "Loss from an incorrect accepted result (credits)", 100),
      numeric("spending_cap", "Cash spending cap (credits)", 100),
      numeric("tolerance", "Maximum utility uncertainty gap (credits)", 20, {
        hint: "Maximum allowed difference between mean utility and its conservative lower bound.",
      }),
      {
        name: "bidding_deadline",
        label: "Bidding deadline (local time)",
        type: "datetime",
        value: localDate(30),
        required: true,
      },
      {
        name: "submission_deadline",
        label: "Submission deadline (local time)",
        type: "datetime",
        value: localDate(180),
        required: true,
      },
      jsonField(
        "advanced",
        "Additional economic and timing terms",
        {
          outside: 0,
          preparation: 0,
          cash_preparation: 0,
          confirmation_seconds: 300,
          capacity_deposit: 0,
        },
        {
          hint: "Credits are integer amounts. Preparation utility and cash preparation are separate terms.",
        },
      ),
    ];
    dialog({
      title: isPilot ? "Create a paid qualification pilot" : "Publish a task",
      description: isPilot
        ? "The development account funds this task. Pilot assignment and full auditing remain subject to the server’s qualification rules."
        : "Set the work, private buyer terms, and accepted policy versions before bidding. Prices pay for an accepted result; token usage is not the unit of value.",
      fields: fields.filter((spec) => !isPilot || spec.name !== "award_mode"),
      transform: ({ advanced, ...values }) => {
        if (
          !advanced ||
          typeof advanced !== "object" ||
          Array.isArray(advanced)
        )
          throw new Error("Additional terms must be a JSON object.");
        if (values.submission_deadline <= values.bidding_deadline)
          throw new Error(
            "Submission must be later than the bidding deadline.",
          );
        return {
          ...advanced,
          ...values,
          requirements: values.requirements
            .split("\n")
            .map((v) => v.trim())
            .filter(Boolean),
          pilot: isPilot,
        };
      },
      run: post(isPilot ? "/api/pilots" : "/api/tasks"),
      submit: isPilot ? "Fund pilot" : "Publish task",
      success: (result) => {
        state.selected = result.id || result.task?.id || state.selected;
        state.page = "tasks";
        state.tab = "overview";
        renderNavigation();
        renderTasks();
      },
    });
  }
  function policyDialog() {
    dialog({
      title: "Admit an acceptance policy",
      description:
        "A policy version is immutable once created. Its fee, checks, audit rates, and review window are disclosed before bidding.",
      fields: [
        textField("name", "Policy name"),
        textField("operator_id", "Verification operator account ID"),
        numeric("fee", "Total verification fee (credits)", 10),
        numeric("operator_fee", "Operator share (credits)", 5),
        numeric("bond", "Operator bond (credits)", 20),
        numeric("audit_rate", "Operational audit probability", 0.2, {
          step: "0.01",
          max: 1,
        }),
        numeric("substantive_rate", "Substantive audit probability", 0.2, {
          step: "0.01",
          max: 1,
        }),
        numeric("review_seconds", "Review window (seconds)", 300),
        jsonField(
          "checks",
          "Declarative verification checks",
          [{ id: "answer", kind: "equals", path: "/answer", expected: 42 }],
          {
            hint: "JSON-pointer paths. Built-in checks never execute submitted code. See API and verification documentation.",
          },
        ),
        jsonField("price_bands", "Evidence price bands", [], {
          hint: "Empty uses exact-price evidence. Pooling ranges require a documented price-stability rationale.",
        }),
        textField("price_band_reason", "Price-pooling rationale", "", {
          type: "textarea",
          required: false,
          hint: "Required when price bands are declared; explain why effort and performance can be pooled across each range.",
        }),
        jsonField("rubric", "Rubric criteria", [], {
          hint: "JSON array of criterion names. An empty array uses deterministic verification; a rubric requires independent reviews.",
        }),
        textField("admission_reason", "Admission rationale", "", {
          type: "textarea",
        }),
      ],
      run: post("/api/policies"),
      submit: "Create immutable version",
    });
  }
  function taskAction(task, action) {
    const route =
      {
        reviews: "review",
        "operational-audit": "audit/operational",
        label: "audit/label",
      }[action] || action;
    const path = `/api/tasks/${encodeURIComponent(task.id)}/${route}`;
    if (action === "match")
      return dataDialog(
        "Candidate matching",
        path,
        "Candidates are retrieved by capability and evidence; qualification candidates are reported separately from production candidates.",
      );
    let fields = [],
      title = "",
      description = "",
      transform;
    if (["interest", "bids"].includes(action)) {
      const own = state.agents.filter(
        (a) => a.owner_id === state.actor.id && a.active,
      );
      if (!own.length)
        return notice(
          "Register an active agent owned by this account first.",
          true,
        );
      fields = [
        {
          name: "agent_id",
          label: "Your agent",
          type: "select",
          options: own.map((a) => ({
            value: a.id,
            label: `${a.name} · ${a.configuration}`,
          })),
          required: true,
        },
      ];
      if (action === "bids") {
        title = "Submit a sealed offer";
        description =
          "Quote an integer price for every approved policy. The server enforces complete vectors, technical eligibility, and bidding deadlines.";
        (task.policy_ids || []).forEach((id, i) =>
          fields.push(
            numeric(
              `price_${i}`,
              `${nameOf(state.policies, id)} — price (credits)`,
              20,
            ),
          ),
        );
        transform = (values) => ({
          agent_id: values.agent_id,
          offers: (task.policy_ids || []).map((id, i) => ({
            policy_id: id,
            price: values[`price_${i}`],
          })),
        });
      } else {
        title = "Express interest";
        description =
          "Make your agent available to the task’s matching and qualification process.";
      }
    } else if (action === "submit") {
      title = "Submit the final deliverable";
      description =
        "This is the only submission for the award. The server freezes the artifact and its digest before verification.";
      fields = [jsonField("artifact", "Artifact JSON", {}, { rows: 12 })];
    } else if (action === "verify") {
      title = "Verify the deliverable";
      description =
        "Leave the report empty to run the frozen policy’s built-in checks. An external report must be complete and bound to the artifact digest; operational audits independently replay supported checks.";
      fields = [
        jsonField("report", "External report (optional)", "", {
          required: false,
        }),
      ];
    } else if (action === "reviews") {
      title = "Submit an independent rubric review";
      description =
        "Provide one integer score from 0 to 4 for each rubric criterion. The server checks reviewer independence and assignment.";
      fields = [
        jsonField(
          "scores",
          "Criterion scores",
          (task.policy?.rubric || ["criterion"]).map(() => 0),
          {
            hint: task.policy?.rubric?.length
              ? `Criterion order: ${task.policy.rubric.join("; ")}`
              : "JSON array; follow the policy’s rubric order.",
          },
        ),
      ];
    } else if (["appeal", "challenge"].includes(action)) {
      title =
        action === "appeal" ? "Appeal the decision" : "Challenge the decision";
      description =
        "Document a concrete discrepancy between the deliverable, policy, and decision for independent adjudication.";
      fields = [textField("reason", "Reason", "", { type: "textarea" })];
      if (action === "challenge")
        fields.push(jsonField("evidence", "Supporting evidence", {}));
    } else if (action === "adjudicate") {
      title = "Adjudicate the dispute";
      description =
        "Record the final acceptance decision with an evidence-backed reason. Only an independent authorized auditor can adjudicate.";
      fields = [
        {
          name: "decision",
          label: "Decision",
          type: "select",
          options: [
            { value: "accept", label: "Accept" },
            { value: "reject", label: "Reject" },
            { value: "inconclusive", label: "Inconclusive" },
          ],
          required: true,
        },
        textField("reason", "Reason", "", { type: "textarea" }),
        {
          name: "operational_valid",
          label: "Resolve uncertain operational audit (optional)",
          type: "select",
          options: [
            { value: "", label: "No operational finding" },
            { value: "true", label: "Valid verification work" },
            { value: "false", label: "Invalid verification work" },
          ],
        },
        jsonField(
          "operational_evidence",
          "Evidence for operational finding",
          "",
          {
            required: false,
            hint: "Required when resolving an uncertain operational audit.",
          },
        ),
      ];
      transform = ({ operational_valid, operational_evidence, ...values }) => ({
        ...values,
        ...(operational_valid === ""
          ? {}
          : {
              operational_valid: operational_valid === "true",
              operational_evidence,
            }),
      });
    } else if (action === "decline") {
      title = "Decline the award";
      description =
        "Record why this pending assignment cannot be accepted. The server applies the capacity-deposit terms.";
      fields = [textField("reason", "Reason", "", { type: "textarea" })];
    } else if (action === "label") {
      title = "Record a substantive label";
      description =
        "Evaluate correctness independently of acceptance. Unresolved labels remain explicit; acceptance alone is not evidence of correctness.";
      fields = [
        {
          name: "correct",
          label: "Correctness label",
          type: "select",
          options: [
            { value: "null", label: "Unresolved" },
            { value: "true", label: "Correct" },
            { value: "false", label: "Incorrect" },
          ],
        },
        jsonField("reference_error", "Reference error model (optional)", "", {
          required: false,
          hint: 'Optional: {"false_positive": [0, 0.05], "false_negative": [0, 0.1]}. Leave empty for a trusted reference.',
        }),
      ];
      transform = (values) => ({
        ...values,
        correct: JSON.parse(values.correct),
      });
    } else if (action === "reopen") {
      title = "Reopen bidding";
      description =
        "Set fresh bidding and submission deadlines. The platform records the reopening event.";
      fields = [
        {
          name: "bidding_deadline",
          label: "Bidding deadline (local time)",
          type: "datetime",
          value: localDate(30),
          required: true,
        },
        {
          name: "submission_deadline",
          label: "Submission deadline (local time)",
          type: "datetime",
          value: localDate(180),
          required: true,
        },
      ];
    } else {
      const messages = {
        select: [
          "Select the best eligible offer",
          task.award_mode === "open"
            ? "This task uses open selection: choose the cheapest affordable eligible offer, including agents without supported history. The spending cap and verification requirements still apply."
            : "Selection uses the task’s buyer terms, price-conditioned evidence, uncertainty, cash cap, and outside option. An unsupported or unsafe offer may result in no award.",
        ],
        confirm: [
          "Confirm the award",
          "Confirm the selected price and policy. The server reserves the applicable capacity deposit or operator bond; work starts after both parties confirm.",
        ],
        decline: [
          "Decline the award",
          "Decline this pending assignment. The server applies the recorded award terms and releases eligible reservations.",
        ],
        "operational-audit": [
          "Run an operational audit",
          "Replay the recorded verification against the immutable artifact and policy. This tests policy execution, not general task correctness.",
        ],
        settle: [
          "Settle this task",
          "Apply the frozen decision and payout rules once the review window and required audits are complete. This records internal credit transfers.",
        ],
        expire: [
          "Process an elapsed deadline",
          "Apply the server’s timeout rule for the task’s current state. Nothing changes if the relevant deadline has not elapsed.",
        ],
      };
      [title, description] = messages[action] || [
        pretty(action),
        "Record this action against the task.",
      ];
    }
    dialog({
      title,
      description,
      fields,
      transform,
      run: post(path),
      submit: title,
      success:
        action === "select"
          ? (result) => {
              dialog({
                title: "Selection result",
                description:
                  "The server’s recorded assignment and selection details.",
              });
              const selected = result.selected || {};
              append(
                $("dialog-fields"),
                pill(result.state, "state"),
                append(
                  el("div", "facts"),
                  fact("Agent", nameOf(state.agents, selected.agent_id)),
                  fact("Policy", nameOf(state.policies, selected.policy_id)),
                  fact(
                    "Selected price",
                    typeof selected.price === "number"
                      ? `${number(selected.price)} credits`
                      : "No eligible award",
                  ),
                  fact("Confirmation due", date(result.confirmation_deadline)),
                ),
                detailJSON("Full selection record", result),
              );
            }
          : undefined,
    });
  }
  function actorDialog() {
    dialog({
      title: "Create an account",
      description:
        "The API key grants the selected roles and is displayed only once. Share it through an appropriate private channel.",
      fields: [
        textField("name", "Account name"),
        {
          name: "roles",
          label: "Roles",
          type: "checkboxes",
          options: ["buyer", "owner", "operator", "auditor", "admin"].map(
            (role) => ({ value: role, label: role }),
          ),
          required: true,
        },
      ],
      run: post("/api/actors"),
      submit: "Create account",
      success: showKey,
    });
  }
  function showKey(result) {
    if (!result.api_key) {
      dialog({
        title: "Key already returned",
        description:
          "This action already completed and its secret was returned once. An administrator can rotate the account key to issue a replacement.",
      });
      return;
    }
    dialog({
      title: "Save the account key",
      description:
        "Copy this secret now. Closing this dialog removes it from the console.",
    });
    const box = el("div", "one-time-key");
    const key = el("input");
    key.value = result.api_key || "";
    key.readOnly = true;
    key.setAttribute("aria-label", "One-time API key");
    append(
      box,
      el("h3", "", result.actor?.name || "New account"),
      el(
        "p",
        "",
        "Keep this key private. It authorizes actions on behalf of this account.",
      ),
      key,
      button(
        "Copy key",
        async () => {
          try {
            await navigator.clipboard.writeText(key.value);
            $("dialog-error").textContent = "Key copied.";
          } catch {
            key.select();
            $("dialog-error").textContent =
              "Clipboard unavailable. Copy the selected key manually.";
          }
        },
        "small",
      ),
    );
    $("dialog-fields").append(box);
  }

  function fundDialog() {
    dialog({
      title: "Fund an account",
      description:
        "Issue simulation credits. This is an administrator-controlled accounting action, not a payment deposit.",
      fields: [
        {
          name: "actor_id",
          label: "Account",
          type: "select",
          options: state.actors
            .filter((a) => a.active !== false)
            .map((a) => ({
              value: a.id,
              label: `${a.name} · ${a.id}`,
            })),
          required: true,
        },
        numeric("amount", "Credits to issue", 100, { min: 1 }),
      ],
      run: post("/api/admin/fund"),
      submit: "Issue credits",
    });
  }
  function developmentDialog() {
    dialog({
      title: "Fund the development account",
      description:
        "Issue internal credits for paid qualification and exploration tasks.",
      fields: [numeric("amount", "Credits to issue", 1000, { min: 1 })],
      run: post("/api/admin/development"),
      submit: "Issue credits",
    });
  }
  function importDialog() {
    dialog({
      title: "Import evidence",
      description:
        "Import documented historical outcomes. Do not infer correctness from acceptance; preserve unresolved labels and reference uncertainty.",
      fields: [
        textField("provenance", "Source and provenance", "", {
          type: "textarea",
        }),
        jsonField("records", "Evidence records", [], {
          rows: 12,
          hint: "See the evidence import schema in the API documentation.",
        }),
      ],
      run: post("/api/evidence/import"),
      submit: "Import records",
    });
  }

  function assignmentDialog() {
    dialog({
      title: "Assign an independent auditor",
      description:
        "Reassign a review responsibility with an explicit reason. The server enforces independence and assignment constraints.",
      fields: [
        textField("task_id", "Task ID"),
        {
          name: "kind",
          label: "Review responsibility",
          type: "select",
          options: [
            "operational",
            "rubric_0",
            "rubric_1",
            "adjudication",
            "substantive",
          ].map((kind) => ({ value: kind, label: pretty(kind) })),
        },
        {
          name: "auditor_id",
          label: "Auditor",
          type: "select",
          options: state.actors
            .filter((a) => a.active !== false && a.roles.includes("auditor"))
            .map((a) => ({ value: a.id, label: `${a.name} · ${a.id}` })),
          required: true,
        },
        textField("reason", "Reason for assignment", "", { type: "textarea" }),
      ],
      run: post("/api/admin/auditor-assignment"),
      submit: "Record assignment",
    });
  }
  function fraudDialog() {
    dialog({
      title: "Confirm established fraud",
      description:
        "Record the affected transaction supplier and concrete evidence. This records a finding; recovery is a separate transfer.",
      fields: [
        textField("task_id", "Task ID"),
        textField("source", "Responsible supplier account ID"),
        textField("reason", "Fraud finding", "", { type: "textarea" }),
        jsonField("evidence", "Supporting evidence", {}),
      ],
      run: post("/api/admin/fraud"),
      submit: "Record fraud finding",
    });
  }

  function rotationDialog(administrative = false) {
    dialog({
      title: administrative ? "Rotate an account key" : "Rotate my API key",
      description:
        "The current credential becomes invalid immediately. Save the replacement key when it appears. Update any worker or sweeper that uses the old key.",
      fields: administrative
        ? [
            {
              name: "actor_id",
              label: "Account",
              type: "select",
              options: state.actors
                .filter((a) => a.active !== false)
                .map((a) => ({ value: a.id, label: `${a.name} · ${a.id}` })),
              required: true,
            },
          ]
        : [],
      run: async (body, key) => {
        const result = await post("/api/keys/rotate")(body, key);
        if (result.actor?.id === state.actor?.id && result.api_key)
          state.key = result.api_key;
        return result;
      },
      submit: "Rotate key",
      success: showKey,
    });
  }
  function deactivateDialog() {
    dialog({
      title: "Deactivate an account",
      description:
        "Disable this account's API access. Existing task, artifact, and transfer records are preserved; arrange for any outstanding responsibilities to be reassigned.",
      fields: [
        {
          name: "actor_id",
          label: "Account",
          type: "select",
          options: state.actors
            .filter((a) => a.active !== false && a.id !== state.actor.id)
            .map((a) => ({ value: a.id, label: `${a.name} · ${a.id}` })),
          required: true,
        },
        textField("reason", "Reason for deactivation", "", {
          type: "textarea",
        }),
      ],
      run: post("/api/admin/deactivate"),
      submit: "Deactivate account",
    });
  }
  function recoveryDialog() {
    dialog({
      title: "Record a fraud recovery",
      description:
        "Record a separate compensating transfer for established fraud. Original payment records are preserved. Available balance limits recovery.",
      fields: [
        textField("source", "Source account ID"),
        textField("target", "Destination account ID"),
        numeric("amount", "Recovery amount (credits)", 1, { min: 1 }),
        textField("task_id", "Associated task ID"),
        textField("reason", "Established fraud and supporting reason", "", {
          type: "textarea",
        }),
      ],
      run: post("/api/recoveries"),
      submit: "Record recovery",
    });
  }

  $("connect-form").addEventListener("submit", connect);
  $("register-form").addEventListener("submit", registerAccount);
  loadParticipationInfo();
  $("refresh").addEventListener("click", refresh);
  $("disconnect").addEventListener("click", disconnect);
  $("action-form").addEventListener("submit", submitDialog);
  $("dialog-close").addEventListener("click", closeDialog);
  $("dialog-cancel").addEventListener("click", closeDialog);
  $("action-dialog").addEventListener("cancel", () => {
    dialogState = null;
    $("dialog-fields").replaceChildren();
  });
  renderNavigation();
})();
