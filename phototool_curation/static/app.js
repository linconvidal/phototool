(() => {
  const interactiveSelector = [
    "button",
    "input",
    "select",
    "textarea",
    "[contenteditable]",
  ].join(",");

  const pressedSelector = [
    "button:not(:disabled)",
    "a.nav-button:not(.disabled)",
    "a.review-title",
    "a.header-nav-button",
    "a.filter-clear",
    "a.active-filter-chip",
    "a.active-filters-clear",
    "summary.filter-toggle",
    "[data-pressable='true']",
    ".photo-card > a",
  ].join(",");

  const isInteractiveNode = (node) =>
    Boolean(node?.isContentEditable || node?.closest?.(interactiveSelector));

  const keyboardNavigationBlocked = (event, activeElement = null) =>
    Boolean(
      event.defaultPrevented ||
        event.isComposing ||
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        event.shiftKey ||
        !["ArrowLeft", "ArrowRight"].includes(event.key) ||
        isInteractiveNode(event.target) ||
        isInteractiveNode(activeElement),
    );

  const navigationUrlForEvent = (event, review, activeElement = null) => {
    if (!review || keyboardNavigationBlocked(event, activeElement)) return null;
    return event.key === "ArrowLeft"
      ? review.dataset.previousUrl || null
      : review.dataset.nextUrl || null;
  };

  const shouldCloseQuickEditor = (card, activeElement) =>
    Boolean(
      card &&
        (card.classList?.contains("is-quick-open") ||
          card.querySelector?.(".quick-editor")?.contains(activeElement)),
    );

  const PHOTO_TRANSITION_STORAGE_KEY = "phototool:photo-transition";
  const ACTIVE_PHOTO_TRANSITION_NAME = "active-photo";
  const REVIEW_CONTROLS_TRANSITION_CLASS = "is-review-controls-transition";
  const DETAIL_NEXT_TRANSITION_TYPE = "photo-next";
  const DETAIL_PREVIOUS_TRANSITION_TYPE = "photo-previous";

  const safeUrl = (value, base = "http://phototool.local/") => {
    try {
      return value ? new URL(value, base) : null;
    } catch (_error) {
      return null;
    }
  };

  const photoIdFromPathname = (pathname) => {
    const match = String(pathname || "").match(/^\/photo\/([^/]+)$/);
    if (!match) return null;
    try {
      return decodeURIComponent(match[1]);
    } catch (_error) {
      return match[1];
    }
  };

  const isGalleryPathname = (pathname) => String(pathname || "") === "/";

  const sameOriginUrls = (first, second) => Boolean(first && second && first.origin === second.origin);

  const classifyPhotoTransitionNavigation = (fromValue, toValue, storedIntent = null) => {
    const fromUrl = safeUrl(fromValue);
    const toUrl = safeUrl(toValue, fromUrl?.href || undefined);
    if (!fromUrl || !toUrl || !sameOriginUrls(fromUrl, toUrl)) return null;

    const fromPhotoId = photoIdFromPathname(fromUrl.pathname);
    const toPhotoId = photoIdFromPathname(toUrl.pathname);
    if (!fromPhotoId && toPhotoId) {
      return { kind: "gallery-to-detail", photoId: toPhotoId };
    }
    if (fromPhotoId && !toPhotoId && isGalleryPathname(toUrl.pathname)) {
      return { kind: "detail-to-gallery", photoId: fromPhotoId };
    }
    if (fromPhotoId && toPhotoId && fromPhotoId !== toPhotoId) {
      return {
        kind: "detail-step",
        fromPhotoId,
        toPhotoId,
        direction: storedIntent?.direction || null,
      };
    }
    return null;
  };

  const supportsCrossDocumentViewTransitions = (scope = globalThis) =>
    Boolean(
      scope &&
        "onpageswap" in scope &&
        "onpagereveal" in scope &&
        "navigation" in scope,
    );

  const supportsSameDocumentViewTransitions = (documentObject) =>
    typeof documentObject?.startViewTransition === "function";

  const supportsViewTransitionTypes = (viewTransition) =>
    typeof viewTransition?.types?.add === "function";

  const supportsViewTransitionTypeSelector = (scope = globalThis) =>
    Boolean(
      scope?.CSS?.supports?.("selector(html:active-view-transition-type(photo-next))"),
    );

  const prefersReducedMotion = (scope = globalThis) =>
    Boolean(scope?.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);

  const shouldSkipViewTransition = (scope = globalThis) => prefersReducedMotion(scope);

  const photoTransitionElements = (root) => [
    ...(root?.querySelectorAll?.("[data-transition-photo='true']") || []),
  ];

  const cleanupViewTransitionState = (root = typeof document !== "undefined" ? document : null) => {
    for (const element of photoTransitionElements(root)) {
      if (element?.dataset?.viewTransitionActive === "true") {
        element.style.viewTransitionName = "";
        delete element.dataset.viewTransitionActive;
      }
    }
    const html = root?.documentElement || (typeof document !== "undefined" ? document.documentElement : null);
    html?.classList?.remove(REVIEW_CONTROLS_TRANSITION_CLASS);
  };

  const applyPhotoTransitionName = (
    root,
    photoId,
    name = ACTIVE_PHOTO_TRANSITION_NAME,
  ) => {
    if (!root || !photoId) return null;
    let selected = null;
    for (const element of photoTransitionElements(root)) {
      const matches = element?.dataset?.photoId === String(photoId);
      if (matches && selected === null) {
        element.style.viewTransitionName = name;
        element.dataset.viewTransitionActive = "true";
        selected = element;
      } else if (element?.dataset?.viewTransitionActive === "true") {
        element.style.viewTransitionName = "";
        delete element.dataset.viewTransitionActive;
      }
    }
    return selected;
  };

  const addViewTransitionType = (viewTransition, type) => {
    if (!type || !supportsViewTransitionTypes(viewTransition)) return false;
    viewTransition.types.add(type);
    return true;
  };

  const viewTransitionTypeForDirection = (direction) => {
    if (direction === "next" || direction === DETAIL_NEXT_TRANSITION_TYPE) {
      return DETAIL_NEXT_TRANSITION_TYPE;
    }
    if (direction === "previous" || direction === DETAIL_PREVIOUS_TRANSITION_TYPE) {
      return DETAIL_PREVIOUS_TRANSITION_TYPE;
    }
    return null;
  };

  const shortMonthsPtBr = [
    "jan",
    "fev",
    "mar",
    "abr",
    "mai",
    "jun",
    "jul",
    "ago",
    "set",
    "out",
    "nov",
    "dez",
  ];

  const dateRangeLabel = (start, end) => {
    if (start && end) return `${start} – ${end}`;
    if (start) return `Desde ${start}`;
    if (end) return `Até ${end}`;
    return "Todo o arquivo";
  };

  const setHidden = (element, hidden) => {
    if (!element) return;
    if (hidden) element.setAttribute("hidden", "");
    else element.removeAttribute("hidden");
  };

  const updateDateRangeLabels = (root, start, end) => {
    for (const label of root?.querySelectorAll?.(".date-current-range") || []) {
      label.textContent = dateRangeLabel(start, end);
    }
  };

  const updateDateInputs = (root, start, end) => {
    const startInput = root?.querySelector?.("[data-date-bound='start']");
    const endInput = root?.querySelector?.("[data-date-bound='end']");
    if (!startInput || !endInput) return false;
    startInput.value = start || "";
    endInput.value = end || "";
    updateDateRangeLabels(root, startInput.value, endInput.value);
    return true;
  };

  const updateDateBreadcrumb = (root, { year = "", month = "", day = "" } = {}) => {
    const yearCrumb = root?.querySelector?.("[data-date-crumb='year']");
    const monthCrumb = root?.querySelector?.("[data-date-crumb='month']");
    const dayCrumb = root?.querySelector?.("[data-date-crumb='day']");
    if (yearCrumb) {
      yearCrumb.textContent = year || "";
      yearCrumb.dataset.dateYear = year || "";
      setHidden(yearCrumb, !year);
    }
    if (monthCrumb) {
      const monthNumber = Number(month);
      monthCrumb.textContent = monthNumber ? shortMonthsPtBr[monthNumber - 1] : "";
      monthCrumb.dataset.dateYear = year || "";
      monthCrumb.dataset.dateMonth = month || "";
      setHidden(monthCrumb, !month);
    }
    if (dayCrumb) {
      dayCrumb.textContent = day ? String(day).padStart(2, "0") : "";
      setHidden(dayCrumb, !day);
    }
  };

  const showDateLevel = (root, level, year = "", month = "") => {
    for (const panel of root?.querySelectorAll?.("[data-date-level-panel]") || []) {
      const panelLevel = panel.dataset.dateLevelPanel;
      const visible =
        (level === "year" && panelLevel === "year") ||
        (level === "month" &&
          panelLevel === "month" &&
          panel.dataset.dateYear === String(year)) ||
        (level === "day" &&
          panelLevel === "day" &&
          panel.dataset.dateYear === String(year) &&
          panel.dataset.dateMonth === String(month));
      setHidden(panel, !visible);
    }
  };

  const setDateActiveChoices = (root, { year = "", month = "", day = "" } = {}) => {
    for (const candidate of root?.querySelectorAll?.("[data-date-choice='true']") || []) {
      const level = candidate.dataset.dateLevel;
      const active =
        (level === "year" && year && candidate.dataset.dateYear === String(year)) ||
        (level === "month" &&
          month &&
          candidate.dataset.dateYear === String(year) &&
          candidate.dataset.dateMonth === String(month)) ||
        (level === "day" &&
          day &&
          candidate.dataset.dateYear === String(year) &&
          candidate.dataset.dateMonth === String(month) &&
          candidate.dataset.dateDay === String(day));
      candidate.classList.toggle("is-active", Boolean(active));
      candidate.setAttribute("aria-pressed", active ? "true" : "false");
    }
  };

  const setDateChoiceSelected = (choice, root = null) => {
    const drilldown = choice?.closest?.("[data-date-drilldown]") || root;
    if (!choice || !drilldown) return false;
    const year = choice.dataset.dateYear || "";
    const month = choice.dataset.dateMonth || "";
    const day = choice.dataset.dateDay || "";
    const level = choice.dataset.dateLevel;
    updateDateInputs(drilldown, choice.dataset.dateStart || "", choice.dataset.dateEnd || "");
    setDateActiveChoices(drilldown, { year, month, day });
    updateDateBreadcrumb(drilldown, { year, month, day });
    showDateLevel(drilldown, level === "year" ? "month" : "day", year, month);
    return true;
  };

  const showDateView = (button, root = null) => {
    const drilldown = button?.closest?.("[data-date-drilldown]") || root;
    if (!button || !drilldown) return false;
    showDateLevel(
      drilldown,
      button.dataset.dateView || "year",
      button.dataset.dateYear || "",
      button.dataset.dateMonth || "",
    );
    return true;
  };

  const clearDateDraft = (button, root = null) => {
    const drilldown = button?.closest?.("[data-date-drilldown]") || root;
    if (!drilldown) return false;
    updateDateInputs(drilldown, "", "");
    setDateActiveChoices(drilldown, {});
    updateDateBreadcrumb(drilldown, {});
    showDateLevel(drilldown, "year");
    drilldown.querySelector?.("[data-date-bound='start']")?.focus?.({ preventScroll: true });
    return true;
  };

  const updateDateIntervalDraft = (control) => {
    const drilldown = control?.closest?.("[data-date-drilldown]");
    if (!control || !drilldown) return false;
    setDateActiveChoices(drilldown, {});
    updateDateBreadcrumb(drilldown, {});
    updateDateRangeLabels(
      drilldown,
      drilldown.querySelector("[data-date-bound='start']")?.value || "",
      drilldown.querySelector("[data-date-bound='end']")?.value || "",
    );
    return true;
  };

  const setFilterChoiceSelected = (control) => {
    const choice = control?.closest?.(".filter-choice");
    const group = choice?.closest?.(".filter-choice-grid");
    if (!choice || !group) return false;
    for (const candidate of group.querySelectorAll(".filter-choice")) {
      const selected = candidate === choice;
      candidate.classList.toggle("is-active", selected);
      candidate.dataset.selected = selected ? "true" : "false";
    }
    return true;
  };

  const restoreFilterChoiceSelections = (root) => {
    for (const group of root?.querySelectorAll?.(".filter-choice-grid") || []) {
      const active = group.querySelector(".filter-choice.is-active");
      if (!active) continue;
      for (const input of group.querySelectorAll(".filter-choice input[type='radio']")) {
        input.checked = input.closest(".filter-choice") === active;
      }
    }
  };

  const updatePickerDraftValue = (control) => {
    const value = control?.closest?.(".filter-popover")?.querySelector?.(
      ".filter-trigger-value",
    );
    if (!control || !value) return false;
    value.textContent = control.value.trim() || control.dataset.emptyLabel || "";
    return true;
  };

  const clearFilterDraft = (button, root) => {
    const control = root?.getElementById?.(button?.dataset?.clearFilter || "");
    if (!control) return false;
    control.value = "";
    updatePickerDraftValue(control);
    control.focus?.({ preventScroll: true });
    return true;
  };

  const isAppliedFilterClearLink = (node) =>
    Boolean(node?.closest?.("a.active-filter-chip[data-applied-clear-query]"));

  let suppressNextCardClick = null;

  const setSuppressedCardClick = (card, now = performance.now()) => {
    suppressNextCardClick = { card, expiresAt: now + 1500 };
  };

  const shouldSuppressCardClick = (card, now = performance.now()) => {
    if (!suppressNextCardClick) return false;
    const shouldSuppress =
      suppressNextCardClick.card === card && now <= suppressNextCardClick.expiresAt;
    if (!shouldSuppress || suppressNextCardClick.card === card) suppressNextCardClick = null;
    return shouldSuppress;
  };

  const masonryColumnMetrics = (
    containerWidth,
    gap = 0,
    minColumnWidth = 172,
    maxColumns = 8,
  ) => {
    const safeWidth = Math.max(1, Number(containerWidth) || 1);
    const safeGap = Math.max(0, Number(gap) || 0);
    const safeMin = Math.max(44, Number(minColumnWidth) || 172);
    const safeMax = Math.max(1, Math.floor(Number(maxColumns) || 8));
    const columns = Math.max(
      1,
      Math.min(safeMax, Math.floor((safeWidth + safeGap) / (safeMin + safeGap)) || 1),
    );
    return {
      columns,
      columnWidth: (safeWidth - safeGap * (columns - 1)) / columns,
      gap: safeGap,
    };
  };

  const computeMasonryPositions = (itemHeights, metrics) => {
    const columns = Math.max(1, Math.floor(metrics.columns || 1));
    const gap = Math.max(0, Number(metrics.gap) || 0);
    const columnWidth = Math.max(1, Number(metrics.columnWidth) || 1);
    const columnHeights = Array.from({ length: columns }, () => 0);
    const positions = [];

    for (const rawHeight of itemHeights) {
      const height = Math.max(1, Number(rawHeight) || 1);
      let column = 0;
      for (let index = 1; index < columns; index += 1) {
        if (columnHeights[index] < columnHeights[column]) column = index;
      }
      const x = column * (columnWidth + gap);
      const y = columnHeights[column];
      positions.push({ column, x, y, width: columnWidth, height });
      columnHeights[column] = y + height + gap;
    }

    const height = Math.max(0, ...columnHeights.map((value) => Math.max(0, value - gap)));
    return { positions, height, columnHeights };
  };

  const computeMasonryLayout = (
    itemHeights,
    containerWidth,
    gap = 0,
    minColumnWidth = 172,
    maxColumns = 8,
  ) => {
    const metrics = masonryColumnMetrics(containerWidth, gap, minColumnWidth, maxColumns);
    return { ...metrics, ...computeMasonryPositions(itemHeights, metrics) };
  };

  const layoutViewportHeight = (viewport = {}, documentElement = {}) => {
    const clientHeight = Number(documentElement?.clientHeight);
    if (Number.isFinite(clientHeight) && clientHeight > 0) return clientHeight;
    const innerHeight = Number(viewport?.innerHeight);
    return Number.isFinite(innerHeight) && innerHeight > 0 ? innerHeight : 1;
  };

  const measureReviewImageSize = (aspect, stageWidth, viewportHeight, topbarHeight = 0) => {
    const safeAspect = Math.max(0.01, Number(aspect) || 1);
    const safeWidth = Math.max(1, Number(stageWidth) || 1);
    const maxHeight = Math.max(1, (Number(viewportHeight) || 1) - (Number(topbarHeight) || 0));
    const widthFirstHeight = safeWidth / safeAspect;
    if (widthFirstHeight <= maxHeight) {
      return { width: safeWidth, height: widthFirstHeight, heightLimited: false };
    }
    return { width: maxHeight * safeAspect, height: maxHeight, heightLimited: true };
  };

  const updateHdrDependentControls = (modeControl) => {
    const form = modeControl?.closest?.("form");
    if (!form) return false;
    const disabled = Boolean(modeControl.disabled || modeControl.value !== "1");
    for (const control of form.querySelectorAll?.("[data-hdr-dependent='true']") || []) {
      control.disabled = disabled;
    }
    return !disabled;
  };

  const initializeHdrForms = (root) => {
    for (const modeControl of root?.querySelectorAll?.("[data-hdr-mode='true']") || []) {
      updateHdrDependentControls(modeControl);
    }
  };

  const closeOtherRecipeChannels = (openedChannel) => {
    if (!openedChannel?.open || !openedChannel.matches?.("[data-recipe-channel]")) return 0;
    const recipe = openedChannel.closest?.("[data-recipe-disclosure='true']");
    if (!recipe) return 0;
    let closed = 0;
    for (const channel of recipe.querySelectorAll?.("[data-recipe-channel][open]") || []) {
      if (channel === openedChannel) continue;
      channel.open = false;
      closed += 1;
    }
    return closed;
  };

  const rememberHtmxFocus = (requestElement, activeElement, documentObject) => {
    const id = activeElement?.id || requestElement?.id;
    const root = documentObject?.documentElement;
    if (!id || !root?.dataset) return null;
    root.dataset.restoreFocus = id;
    return id;
  };

  const restoreHtmxFocus = (documentObject) => {
    const root = documentObject?.documentElement;
    const id = root?.dataset?.restoreFocus;
    if (!id) return false;
    const target = documentObject?.getElementById?.(id);
    target?.focus?.({ preventScroll: true });
    delete root.dataset.restoreFocus;
    return Boolean(target);
  };

  const BATCH_SELECTION_STORAGE_KEY = "phototool:batch-selection:v1";
  const BATCH_MODE_STORAGE_KEY = "phototool:batch-mode:v1";

  const normalizeBatchSelection = (value) => {
    if (!Array.isArray(value)) return [];
    const result = [];
    const seen = new Set();
    for (const item of value) {
      const id = typeof item?.id === "string" ? item.id.trim() : "";
      const name = typeof item?.name === "string" ? item.name.trim() : "";
      if (!/^[0-9a-f]{24}$/.test(id) || !name || seen.has(id)) continue;
      seen.add(id);
      result.push({ id, name: name.slice(0, 260) });
    }
    return result;
  };

  const toggleBatchSelection = (selection, item) => {
    const current = normalizeBatchSelection(selection);
    const candidate = normalizeBatchSelection([item])[0];
    if (!candidate) return current;
    if (current.some((entry) => entry.id === candidate.id)) {
      return current.filter((entry) => entry.id !== candidate.id);
    }
    return [...current, candidate];
  };

  const batchPhotoIds = (selection) => normalizeBatchSelection(selection).map((item) => item.id);

  const readBatchSelection = (storage) => {
    try {
      return normalizeBatchSelection(JSON.parse(storage?.getItem?.(BATCH_SELECTION_STORAGE_KEY) || "[]"));
    } catch (_error) {
      return [];
    }
  };

  const writeBatchSelection = (storage, selection) => {
    const normalized = normalizeBatchSelection(selection);
    try {
      storage?.setItem?.(BATCH_SELECTION_STORAGE_KEY, JSON.stringify(normalized));
    } catch (_error) {
      // Session storage may be unavailable. The current DOM still reflects the last action.
    }
    return normalized;
  };

  const readBatchMode = (storage) => {
    try {
      return storage?.getItem?.(BATCH_MODE_STORAGE_KEY) === "true";
    } catch (_error) {
      return false;
    }
  };

  const writeBatchMode = (storage, enabled) => {
    const normalized = enabled === true;
    try {
      storage?.setItem?.(BATCH_MODE_STORAGE_KEY, normalized ? "true" : "false");
    } catch (_error) {
      // Session storage may be unavailable. The current DOM still reflects the choice.
    }
    return normalized;
  };

  const setBatchModeSelected = (control) => {
    const field = control?.closest?.("[data-batch-field]");
    if (!field) return false;
    for (const choice of field.querySelectorAll?.(".batch-mode-choice") || []) {
      const input = choice.querySelector?.("input[type='radio']");
      const selected = input === control;
      choice.classList.toggle("is-active", selected);
      choice.dataset.selected = selected ? "true" : "false";
    }
    const values = field.querySelector?.("[data-batch-values]");
    if (values) values.hidden = control.value !== "set";
    field.dataset.batchModeValue = control.value;
    return true;
  };

  const setBatchValueSelected = (control) => {
    const grid = control?.closest?.(".batch-value-grid");
    if (!grid) return false;
    for (const choice of grid.querySelectorAll?.(".batch-value-choice") || []) {
      const input = choice.querySelector?.("input[type='radio']");
      const selected = input === control;
      choice.classList.toggle("is-active", selected);
      choice.dataset.selected = selected ? "true" : "false";
    }
    return true;
  };

  const initializeBatchModes = (root) => {
    for (const field of root?.querySelectorAll?.("[data-batch-field]") || []) {
      const selected = field.querySelector?.("input[data-batch-mode]:checked");
      if (selected) setBatchModeSelected(selected);
    }
    for (const grid of root?.querySelectorAll?.(".batch-value-grid") || []) {
      const selected = grid.querySelector?.("input[type='radio']:checked");
      if (selected) setBatchValueSelected(selected);
    }
  };

  const batchSelectionFromToggle = (toggle) => ({
    id: toggle?.dataset?.batchId || "",
    name: toggle?.dataset?.batchName || "",
  });

  const renderBatchSelection = (root, selection) => {
    const normalized = normalizeBatchSelection(selection);
    const selectedIds = new Set(batchPhotoIds(normalized));
    for (const toggle of root?.querySelectorAll?.("[data-batch-toggle='true']") || []) {
      const selected = selectedIds.has(toggle.dataset.batchId);
      toggle.classList.toggle("is-selected", selected);
      toggle.setAttribute("aria-pressed", selected ? "true" : "false");
      const verb = selected ? "Remover" : "Selecionar";
      toggle.setAttribute(
        "aria-label",
        `${verb} ${toggle.dataset.batchName || "fotografia"} ${selected ? "da" : "para"} curadoria em lote`,
      );
    }
    for (const photo of root?.querySelectorAll?.("[data-batch-photo='true']") || []) {
      photo.classList.toggle("is-batch-selected", selectedIds.has(photo.dataset.batchId));
    }
    for (const workspace of root?.querySelectorAll?.("[data-batch-workspace='true']") || []) {
      workspace.hidden = normalized.length === 0;
      const count = workspace.querySelector?.("[data-batch-count='true']");
      const countLabel = workspace.querySelector?.("[data-batch-count-label='true']");
      const hiddenIds = workspace.querySelector?.("[data-batch-photo-ids='true']");
      const list = workspace.querySelector?.("[data-batch-selected-list='true']");
      if (count) count.textContent = String(normalized.length);
      if (countLabel) countLabel.textContent = normalized.length === 1 ? "selecionada" : "selecionadas";
      if (hiddenIds) hiddenIds.value = JSON.stringify(batchPhotoIds(normalized));
      if (!list) continue;
      list.replaceChildren();
      for (const item of normalized) {
        const chip = root.createElement("span");
        chip.className = "batch-selected-chip";
        const label = root.createElement("span");
        label.textContent = item.name;
        const remove = root.createElement("button");
        remove.type = "button";
        remove.dataset.batchRemove = item.id;
        remove.setAttribute("aria-label", `Remover ${item.name} da seleção`);
        remove.textContent = "×";
        chip.append(label, remove);
        list.append(chip);
      }
    }
    return normalized;
  };

  const renderBatchMode = (root, enabled, selection) => {
    const active = enabled === true;
    const count = normalizeBatchSelection(selection).length;
    root?.documentElement?.classList?.toggle?.("is-batch-mode", active);
    if (root?.documentElement?.dataset) {
      root.documentElement.dataset.batchMode = active ? "true" : "false";
    }
    for (const toggle of root?.querySelectorAll?.("[data-batch-mode-toggle='true']") || []) {
      toggle.classList.toggle("is-active", active);
      toggle.setAttribute("aria-pressed", active ? "true" : "false");
      toggle.setAttribute(
        "aria-label",
        active ? "Sair do modo de seleção em lote" : "Entrar no modo de seleção em lote",
      );
      toggle.setAttribute(
        "title",
        active ? "Concluir seleção em lote" : "Selecionar fotografias em lote",
      );
      const label = toggle.querySelector?.(".batch-mode-label");
      const countElement = toggle.querySelector?.("[data-batch-mode-count='true']");
      if (label) label.textContent = active ? "Concluir" : "Selecionar";
      if (countElement) countElement.textContent = String(count);
    }
    for (const toggle of root?.querySelectorAll?.("[data-batch-toggle='true']") || []) {
      toggle.hidden = !active;
    }
    for (const workspace of root?.querySelectorAll?.("[data-batch-workspace='true']") || []) {
      workspace.hidden = !active || count === 0;
    }
    return active;
  };

  const addBatchKeywordDraft = (button, root) => {
    const form = button?.closest?.("[data-batch-form='true']");
    const input = form?.querySelector?.("[data-batch-keyword-input='true']");
    const draft = form?.querySelector?.("[data-batch-keyword-draft='true']");
    const value = input?.value?.trim?.() || "";
    if (!form || !input || !draft || !value) return false;
    const existing = [...form.querySelectorAll("input[data-batch-keyword-hidden='true']")];
    if (existing.some((item) => item.value.toLocaleLowerCase() === value.toLocaleLowerCase())) {
      input.value = "";
      return true;
    }
    if (existing.length >= 16) return false;
    const hidden = root.createElement("input");
    hidden.type = "hidden";
    hidden.name = "keyword";
    hidden.value = value;
    hidden.dataset.batchKeywordHidden = "true";
    const chip = root.createElement("span");
    chip.className = "batch-keyword-draft-chip";
    chip.dataset.batchKeywordChip = value;
    const label = root.createElement("span");
    label.textContent = value;
    const remove = root.createElement("button");
    remove.type = "button";
    remove.dataset.batchKeywordRemove = value;
    remove.setAttribute("aria-label", `Remover Keyword ${value} do rascunho`);
    remove.textContent = "×";
    chip.append(label, remove);
    draft.append(chip);
    form.append(hidden);
    input.value = "";
    input.focus?.({ preventScroll: true });
    return true;
  };

  const removeBatchKeywordDraft = (button) => {
    const form = button?.closest?.("[data-batch-form='true']");
    const value = button?.dataset?.batchKeywordRemove;
    if (!form || !value) return false;
    for (const input of form.querySelectorAll?.("input[data-batch-keyword-hidden='true']") || []) {
      if (input.value === value) input.remove();
    }
    button.closest?.("[data-batch-keyword-chip]")?.remove?.();
    return true;
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isInteractiveNode,
      keyboardNavigationBlocked,
      navigationUrlForEvent,
      shouldCloseQuickEditor,
      dateRangeLabel,
      updateDateInputs,
      updateDateBreadcrumb,
      showDateLevel,
      setDateChoiceSelected,
      showDateView,
      clearDateDraft,
      updateDateIntervalDraft,
      setFilterChoiceSelected,
      restoreFilterChoiceSelections,
      updatePickerDraftValue,
      clearFilterDraft,
      isAppliedFilterClearLink,
      setSuppressedCardClick,
      shouldSuppressCardClick,
      masonryColumnMetrics,
      computeMasonryPositions,
      computeMasonryLayout,
      layoutViewportHeight,
      measureReviewImageSize,
      updateHdrDependentControls,
      initializeHdrForms,
      closeOtherRecipeChannels,
      rememberHtmxFocus,
      restoreHtmxFocus,
      normalizeBatchSelection,
      toggleBatchSelection,
      batchPhotoIds,
      readBatchSelection,
      writeBatchSelection,
      readBatchMode,
      writeBatchMode,
      setBatchModeSelected,
      setBatchValueSelected,
      batchSelectionFromToggle,
      renderBatchSelection,
      renderBatchMode,
      addBatchKeywordDraft,
      removeBatchKeywordDraft,
      photoIdFromPathname,
      classifyPhotoTransitionNavigation,
      supportsCrossDocumentViewTransitions,
      supportsSameDocumentViewTransitions,
      supportsViewTransitionTypes,
      supportsViewTransitionTypeSelector,
      prefersReducedMotion,
      shouldSkipViewTransition,
      applyPhotoTransitionName,
      cleanupViewTransitionState,
      addViewTransitionType,
      viewTransitionTypeForDirection,
    };
  }

  if (typeof document === "undefined") return;

  let activeBatchSelection = readBatchSelection(window.sessionStorage);
  let activeBatchMode = readBatchMode(window.sessionStorage);

  const persistBatchSelection = (selection) => {
    activeBatchSelection = writeBatchSelection(window.sessionStorage, selection);
    renderBatchSelection(document, activeBatchSelection);
    renderBatchMode(document, activeBatchMode, activeBatchSelection);
    return activeBatchSelection;
  };

  const persistBatchMode = (enabled) => {
    activeBatchMode = writeBatchMode(window.sessionStorage, enabled);
    renderBatchMode(document, activeBatchMode, activeBatchSelection);
    return activeBatchMode;
  };

  const initializeBatchSelection = () => {
    const stored = readBatchSelection(window.sessionStorage);
    if (stored.length || !activeBatchSelection.length) activeBatchSelection = stored;
    activeBatchMode = readBatchMode(window.sessionStorage);
    renderBatchSelection(document, activeBatchSelection);
    renderBatchMode(document, activeBatchMode, activeBatchSelection);
    initializeBatchModes(document);
  };

  const readCssNumber = (element, propertyName, fallback) => {
    const value = window.getComputedStyle(element).getPropertyValue(propertyName).trim();
    const parsed = Number.parseFloat(value);
    return Number.isFinite(parsed) ? parsed : fallback;
  };

  const readMasonryGap = (gallery) => {
    const style = window.getComputedStyle(gallery);
    const rowGap = Number.parseFloat(style.rowGap);
    if (Number.isFinite(rowGap)) return rowGap;
    const gap = Number.parseFloat(style.gap);
    return Number.isFinite(gap) ? gap : 0;
  };

  let pendingPhotoNavigation = null;
  let crossDocumentPhotoTransitionActive = false;

  const urlsMatch = (first, second) => Boolean(first && second && first.href === second.href);

  const readStoredPhotoIntent = (fromUrl, toUrl) => {
    try {
      const raw = window.sessionStorage?.getItem(PHOTO_TRANSITION_STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      const storedFrom = safeUrl(parsed.from);
      const storedTo = safeUrl(parsed.to, storedFrom?.href || window.location.href);
      if ((!fromUrl || urlsMatch(storedFrom, fromUrl)) && urlsMatch(storedTo, toUrl)) return parsed;
    } catch (_error) {
      try {
        window.sessionStorage?.removeItem(PHOTO_TRANSITION_STORAGE_KEY);
      } catch (_storageError) {
        // Storage may be disabled; the URL-derived fallback remains authoritative.
      }
    }
    return null;
  };

  const writeStoredPhotoIntent = (intent) => {
    pendingPhotoNavigation = intent;
    try {
      window.sessionStorage?.setItem(PHOTO_TRANSITION_STORAGE_KEY, JSON.stringify(intent));
    } catch (_error) {
      // Session storage is a convenience for the incoming document, not a dependency.
    }
  };

  const clearStoredPhotoIntent = () => {
    pendingPhotoNavigation = null;
    try {
      window.sessionStorage?.removeItem(PHOTO_TRANSITION_STORAGE_KEY);
    } catch (_error) {
      // Ignore storage denial; transient DOM names are cleaned independently.
    }
  };

  const directionForDetailUrl = (url) => {
    const review = document.querySelector("[data-photo-review]");
    if (!review || !url) return null;
    const previousUrl = safeUrl(review.dataset.previousUrl, window.location.href);
    const nextUrl = safeUrl(review.dataset.nextUrl, window.location.href);
    if (urlsMatch(url, previousUrl)) return "previous";
    if (urlsMatch(url, nextUrl)) return "next";
    return null;
  };

  const rememberPhotoNavigationForUrl = (href, explicitDirection = null) => {
    const fromUrl = safeUrl(window.location.href);
    const toUrl = safeUrl(href, window.location.href);
    const direction = explicitDirection || directionForDetailUrl(toUrl);
    const intent = classifyPhotoTransitionNavigation(fromUrl?.href, toUrl?.href, { direction });
    if (!intent) return null;
    const stored = { ...intent, from: fromUrl.href, to: toUrl.href };
    writeStoredPhotoIntent(stored);
    return stored;
  };

  const rememberPhotoNavigationFromLink = (link) => {
    if (!link || link.target || link.download) return null;
    const direction = link.dataset.photoNav === "previous" || link.dataset.photoNav === "next"
      ? link.dataset.photoNav
      : null;
    return rememberPhotoNavigationForUrl(link.href, direction);
  };

  const skipTransition = (viewTransition) => {
    if (typeof viewTransition?.skipTransition === "function") viewTransition.skipTransition();
  };

  const cleanupAfterPromise = (promise, cleanup) => {
    Promise.resolve(promise)
      .catch(() => {})
      .finally(cleanup);
  };

  const emitViewTransitionEvent = (detail) => {
    try {
      document.dispatchEvent(new CustomEvent("phototool:view-transition", { detail }));
    } catch (_error) {
      // Custom events are diagnostic only; navigation and transitions do not depend on them.
    }
  };

  const applyOutgoingPhotoTransition = (event, intent) => {
    if (intent.kind === "detail-step") {
      const type = supportsViewTransitionTypeSelector(window)
        ? viewTransitionTypeForDirection(intent.direction)
        : null;
      const typed = addViewTransitionType(event.viewTransition, type);
      emitViewTransitionEvent({ phase: "pageswap", kind: intent.kind, type, typed });
      if (!typed) skipTransition(event.viewTransition);
      return;
    }

    const element = applyPhotoTransitionName(document, intent.photoId);
    if (!element) {
      skipTransition(event.viewTransition);
      emitViewTransitionEvent({ phase: "pageswap", kind: intent.kind, photoId: intent.photoId, named: false });
      return;
    }
    emitViewTransitionEvent({ phase: "pageswap", kind: intent.kind, photoId: intent.photoId, named: true });
    crossDocumentPhotoTransitionActive = true;
    cleanupAfterPromise(event.viewTransition.finished, () => {
      crossDocumentPhotoTransitionActive = false;
      cleanupViewTransitionState(document);
    });
  };

  const applyIncomingPhotoTransition = (event, intent) => {
    if (intent.kind === "detail-step") {
      const type = supportsViewTransitionTypeSelector(window)
        ? viewTransitionTypeForDirection(intent.direction)
        : null;
      const typed = addViewTransitionType(event.viewTransition, type);
      emitViewTransitionEvent({ phase: "pagereveal", kind: intent.kind, type, typed });
      if (!typed) skipTransition(event.viewTransition);
      clearStoredPhotoIntent();
      return;
    }

    const element = applyPhotoTransitionName(document, intent.photoId);
    if (!element) {
      skipTransition(event.viewTransition);
      emitViewTransitionEvent({ phase: "pagereveal", kind: intent.kind, photoId: intent.photoId, named: false });
      clearStoredPhotoIntent();
      return;
    }
    emitViewTransitionEvent({ phase: "pagereveal", kind: intent.kind, photoId: intent.photoId, named: true });
    crossDocumentPhotoTransitionActive = true;
    cleanupAfterPromise(event.viewTransition.ready, () => {
      crossDocumentPhotoTransitionActive = false;
      cleanupViewTransitionState(document);
      clearStoredPhotoIntent();
    });
  };

  const intentForPageEvent = (fromUrl, toUrl) => {
    const storedIntent =
      pendingPhotoNavigation || readStoredPhotoIntent(fromUrl, toUrl) || readStoredPhotoIntent(null, toUrl);
    const toHref =
      storedIntent?.to && (!toUrl || urlsMatch(toUrl, fromUrl))
        ? storedIntent.to
        : toUrl?.href || storedIntent?.to;
    return classifyPhotoTransitionNavigation(
      fromUrl?.href || storedIntent?.from,
      toHref,
      storedIntent,
    );
  };

  const prepareLocalSwapTransition = (event) => {
    const target = event.detail?.target;
    if (!target?.matches?.("#review-controls") || shouldSkipViewTransition(window)) {
      event.preventDefault();
      document.documentElement.classList.remove(REVIEW_CONTROLS_TRANSITION_CLASS);
      return;
    }
    document.documentElement.classList.add(REVIEW_CONTROLS_TRANSITION_CLASS);
  };

  const cleanupLocalSwapTransition = () => {
    document.documentElement.classList.remove(REVIEW_CONTROLS_TRANSITION_CLASS);
  };

  const pendingMasonryFrames = new WeakMap();
  const observedMasonryGalleries = new WeakSet();
  const observedMasonryWidths = new WeakMap();
  const masonryResizeObserver =
    typeof ResizeObserver === "undefined"
      ? null
      : new ResizeObserver((entries) => {
          for (const entry of entries) {
            const gallery = entry.target;
            const width = entry.contentRect.width;
            const previous = observedMasonryWidths.get(gallery);
            if (previous === undefined || Math.abs(previous - width) > 0.5) {
              observedMasonryWidths.set(gallery, width);
              scheduleMasonry(gallery);
            }
          }
        });

  const observeMasonryGallery = (gallery) => {
    if (!gallery || observedMasonryGalleries.has(gallery)) return;
    observedMasonryGalleries.add(gallery);
    masonryResizeObserver?.observe(gallery);
  };

  const layoutMasonryGallery = (gallery) => {
    if (!gallery) return null;
    const cards = [...gallery.children].filter((child) =>
      child.matches?.(".photo-card[data-masonry-item='true']"),
    );
    const sentinel = [...gallery.children].find((child) => child.matches?.(".page-sentinel"));
    const containerWidth = gallery.getBoundingClientRect().width;
    if (!cards.length || containerWidth <= 0) {
      gallery.classList.remove("is-masonry-layout");
      gallery.style.removeProperty("height");
      gallery.dataset.masonryLayout = "empty";
      return null;
    }

    const gap = readMasonryGap(gallery);
    const minColumnWidth = readCssNumber(gallery, "--masonry-column-min", 172);
    const maxColumns = readCssNumber(gallery, "--masonry-max-columns", 8);
    const metrics = masonryColumnMetrics(containerWidth, gap, minColumnWidth, maxColumns);
    gallery.style.setProperty("--masonry-column-width", `${metrics.columnWidth}px`);
    gallery.classList.add("is-masonry-layout");

    const heights = cards.map((card) => Math.max(1, card.getBoundingClientRect().height));
    const layout = computeMasonryPositions(heights, metrics);
    cards.forEach((card, index) => {
      const position = layout.positions[index];
      card.style.transform = `translate3d(${position.x}px, ${position.y}px, 0)`;
      card.dataset.masonryColumn = String(position.column);
      card.dataset.masonryTop = String(Math.round(position.y));
    });

    let galleryHeight = layout.height;
    if (sentinel) {
      const sentinelY = galleryHeight + gap;
      gallery.style.setProperty("--masonry-sentinel-y", `${sentinelY}px`);
      const sentinelHeight = Math.max(1, sentinel.getBoundingClientRect().height);
      galleryHeight = sentinelY + sentinelHeight;
    } else {
      gallery.style.removeProperty("--masonry-sentinel-y");
    }
    gallery.style.height = `${Math.ceil(galleryHeight)}px`;
    gallery.dataset.masonryLayout = "ready";
    gallery.dataset.masonryColumns = String(metrics.columns);
    gallery.dataset.masonryGap = String(gap);
    gallery.dataset.masonryCount = String(cards.length);
    return { ...metrics, ...layout, height: galleryHeight };
  };

  function scheduleMasonry(gallery) {
    if (!gallery || pendingMasonryFrames.has(gallery)) return;
    observeMasonryGallery(gallery);
    const frame = window.requestAnimationFrame(() => {
      pendingMasonryFrames.delete(gallery);
      layoutMasonryGallery(gallery);
    });
    pendingMasonryFrames.set(gallery, frame);
  }

  const scheduleMasonryAll = (root = document) => {
    for (const gallery of root.querySelectorAll?.("[data-masonry-gallery='true']") || []) {
      scheduleMasonry(gallery);
    }
  };

  const layoutReviewStage = (stage) => {
    const image = stage?.querySelector?.("[data-review-image='true']");
    if (!stage || !image) return null;
    const width = stage.getBoundingClientRect().width;
    const attrWidth = Number.parseFloat(image.getAttribute("width") || "");
    const attrHeight = Number.parseFloat(image.getAttribute("height") || "");
    const naturalWidth = image.naturalWidth || attrWidth;
    const naturalHeight = image.naturalHeight || attrHeight;
    if (!width || !naturalWidth || !naturalHeight) return null;
    const panel = stage.closest(".review-panel");
    const topbarHeight = panel?.querySelector?.(".review-topbar")?.getBoundingClientRect?.().height || 0;
    const viewportHeight = layoutViewportHeight(window, document.documentElement);
    const size = measureReviewImageSize(naturalWidth / naturalHeight, width, viewportHeight, topbarHeight);
    stage.style.setProperty("--review-stage-height", `${size.height}px`);
    stage.dataset.reviewLayout = "ready";
    stage.dataset.reviewHeightLimited = size.heightLimited ? "true" : "false";
    image.style.width = `${size.width}px`;
    image.style.height = `${size.height}px`;
    return size;
  };

  const pendingReviewFrames = new WeakMap();

  const scheduleReviewStage = (stage) => {
    if (!stage || pendingReviewFrames.has(stage)) return;
    const frame = window.requestAnimationFrame(() => {
      pendingReviewFrames.delete(stage);
      layoutReviewStage(stage);
    });
    pendingReviewFrames.set(stage, frame);
  };

  const scheduleReviewStages = (root = document) => {
    for (const stage of root.querySelectorAll?.("[data-review-stage='true']") || []) {
      scheduleReviewStage(stage);
    }
  };

  const initializeSpatialLayouts = (root = document) => {
    scheduleMasonryAll(root);
    scheduleReviewStages(root);
  };

  const scheduleViewportLayouts = () => initializeSpatialLayouts(document);

  document.addEventListener(
    "load",
    (event) => {
      if (!event.target?.matches?.("img")) return;
      const gallery = event.target.closest("[data-masonry-gallery='true']");
      if (gallery) scheduleMasonry(gallery);
      const stage = event.target.closest("[data-review-stage='true']");
      if (stage) scheduleReviewStage(stage);
    },
    true,
  );

  document.addEventListener(
    "error",
    (event) => {
      if (!event.target?.matches?.("img")) return;
      const gallery = event.target.closest("[data-masonry-gallery='true']");
      if (gallery) scheduleMasonry(gallery);
      const stage = event.target.closest("[data-review-stage='true']");
      if (stage) scheduleReviewStage(stage);
    },
    true,
  );

  document.addEventListener(
    "focusin",
    (event) => scheduleMasonry(event.target.closest?.("[data-masonry-gallery='true']")),
    true,
  );

  document.addEventListener(
    "focusout",
    (event) => {
      const gallery = event.target.closest?.("[data-masonry-gallery='true']");
      if (gallery) window.requestAnimationFrame(() => scheduleMasonry(gallery));
    },
    true,
  );

  window.addEventListener("resize", scheduleViewportLayouts, { passive: true });

  const spatialMutationObserver =
    typeof MutationObserver === "undefined"
      ? null
      : new MutationObserver((mutations) => {
          const galleries = new Set();
          let reviewChanged = false;
          for (const mutation of mutations) {
            for (const node of mutation.addedNodes) {
              if (node.nodeType !== 1) continue;
              if (node.matches?.("[data-masonry-gallery='true']")) galleries.add(node);
              const gallery = node.closest?.("[data-masonry-gallery='true']");
              if (gallery) galleries.add(gallery);
              for (const nested of node.querySelectorAll?.("[data-masonry-gallery='true']") || []) {
                galleries.add(nested);
              }
              if (
                node.matches?.("[data-review-stage='true']") ||
                node.querySelector?.("[data-review-stage='true']")
              ) {
                reviewChanged = true;
              }
            }
            const parentGallery = mutation.target?.closest?.("[data-masonry-gallery='true']");
            if (parentGallery) galleries.add(parentGallery);
          }
          galleries.forEach(scheduleMasonry);
          if (reviewChanged) scheduleReviewStages(document);
        });

  const startSpatialLayouts = () => {
    initializeSpatialLayouts(document);
    if (document.body) spatialMutationObserver?.observe(document.body, {
      childList: true,
      subtree: true,
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startSpatialLayouts, { once: true });
  } else {
    startSpatialLayouts();
  }

  restoreFilterChoiceSelections(document);
  initializeHdrForms(document);
  initializeBatchSelection();
  window.addEventListener("pageshow", () => {
    cleanupViewTransitionState(document);
    cleanupLocalSwapTransition();
    restoreFilterChoiceSelections(document);
    initializeBatchSelection();
    initializeSpatialLayouts(document);
  });

  window.addEventListener("pagehide", () => {
    cleanupLocalSwapTransition();
    if (!crossDocumentPhotoTransitionActive) cleanupViewTransitionState(document);
  });

  if (supportsCrossDocumentViewTransitions(window)) {
    window.addEventListener("pageswap", (event) => {
      if (!event.viewTransition) return;
      cleanupLocalSwapTransition();
      const fromUrl = safeUrl(window.location.href);
      const toUrl = safeUrl(event.activation?.entry?.url, window.location.href);
      const intent = intentForPageEvent(fromUrl, toUrl);
      if (!intent || shouldSkipViewTransition(window)) {
        skipTransition(event.viewTransition);
        return;
      }
      writeStoredPhotoIntent({ ...intent, from: fromUrl.href, to: toUrl.href });
      applyOutgoingPhotoTransition(event, intent);
    });

    window.addEventListener("pagereveal", (event) => {
      if (!event.viewTransition) return;
      cleanupLocalSwapTransition();
      const activation = window.navigation?.activation;
      const fromUrl = safeUrl(activation?.from?.url, window.location.href);
      const toUrl = safeUrl(activation?.entry?.url || window.location.href, window.location.href);
      const intent = intentForPageEvent(fromUrl, toUrl);
      if (!intent || shouldSkipViewTransition(window)) {
        skipTransition(event.viewTransition);
        clearStoredPhotoIntent();
        return;
      }
      applyIncomingPhotoTransition(event, intent);
    });
  }

  const release = (control) => control.classList.remove("is-pressed");
  let contextPressTimer = null;
  let contextPeekTimer = null;
  let contextPressCard = null;
  let contextPressPointerId = null;

  const clearCardPressTimers = () => {
    if (contextPressTimer) window.clearTimeout(contextPressTimer);
    if (contextPeekTimer) window.clearTimeout(contextPeekTimer);
    contextPressTimer = null;
    contextPeekTimer = null;
  };

  const finishCardPressContext = (pointerId = null) => {
    if (pointerId !== null && contextPressPointerId !== pointerId) return;
    const card = contextPressCard;
    clearCardPressTimers();
    contextPressCard = null;
    contextPressPointerId = null;
    if (card && !card.classList.contains("is-quick-open")) {
      window.setTimeout(() => card.classList.remove("is-context-peek"), 90);
    }
  };

  const armCardPressContext = (event) => {
    const link = event.target.closest(".photo-card > a");
    if (!link || event.pointerType === "mouse" || event.button > 0) return;
    const card = link.closest(".photo-card");
    if (!card) return;

    clearCardPressTimers();
    contextPressCard = card;
    contextPressPointerId = event.pointerId;
    contextPeekTimer = window.setTimeout(() => card.classList.add("is-context-peek"), 140);
    contextPressTimer = window.setTimeout(() => {
      setSuppressedCardClick(card);
      setQuickEditor(card, true);
      card.classList.remove("is-context-peek");
      if (typeof navigator.vibrate === "function") navigator.vibrate(8);
    }, 420);
  };

  const setQuickEditor = (card, open) => {
    if (!card) return;
    card.classList.toggle("is-quick-open", open);
    card.dataset.editorOpen = open ? "true" : "false";
    card
      .querySelector("[data-quick-toggle]")
      ?.setAttribute("aria-expanded", open ? "true" : "false");
    scheduleMasonry(card.closest("[data-masonry-gallery='true']"));
  };

  const closeQuickEditor = (card) => {
    setQuickEditor(card, false);
    const active = document.activeElement;
    if (active && card?.contains(active) && typeof active.blur === "function") active.blur();
  };

  document.addEventListener(
    "pointerdown",
    (event) => {
      const control = event.target.closest(pressedSelector);
      if (!control) return;

      control.classList.add("is-pressed");
      const pointerId = event.pointerId;
      const finish = (releaseEvent) => {
        if (releaseEvent.pointerId !== pointerId) return;
        release(control);
        document.removeEventListener("pointerup", finish);
        document.removeEventListener("pointercancel", finish);
      };
      document.addEventListener("pointerup", finish, { passive: true });
      document.addEventListener("pointercancel", finish, { passive: true });

      if (
        control.dataset.vibrate === "true" &&
        typeof navigator.vibrate === "function"
      ) {
        navigator.vibrate(8);
      }
      armCardPressContext(event);
    },
    { passive: true },
  );

  document.addEventListener(
    "pointerup",
    (event) => finishCardPressContext(event.pointerId),
    { passive: true },
  );

  document.addEventListener(
    "pointercancel",
    (event) => finishCardPressContext(event.pointerId),
    { passive: true },
  );

  document.addEventListener("touchend", () => finishCardPressContext(), { passive: true });
  document.addEventListener("touchcancel", () => finishCardPressContext(), { passive: true });

  document.addEventListener("click", (event) => {
    if (isAppliedFilterClearLink(event.target)) return;

    const batchModeToggle = event.target.closest("[data-batch-mode-toggle='true']");
    if (batchModeToggle) {
      event.preventDefault();
      event.stopPropagation();
      persistBatchMode(!activeBatchMode);
      scheduleMasonry(document.querySelector("[data-masonry-gallery='true']"));
      return;
    }

    const batchToggle = event.target.closest("[data-batch-toggle='true']");
    if (batchToggle && activeBatchMode) {
      event.preventDefault();
      event.stopPropagation();
      const updated = toggleBatchSelection(
        activeBatchSelection,
        batchSelectionFromToggle(batchToggle),
      );
      persistBatchSelection(updated);
      scheduleMasonry(batchToggle.closest("[data-masonry-gallery='true']"));
      return;
    }

    const batchRemove = event.target.closest("[data-batch-remove]");
    if (batchRemove) {
      event.preventDefault();
      persistBatchSelection(
        activeBatchSelection.filter((item) => item.id !== batchRemove.dataset.batchRemove),
      );
      return;
    }

    const batchClear = event.target.closest("[data-batch-clear='true']");
    if (batchClear) {
      event.preventDefault();
      persistBatchSelection([]);
      batchClear.disabled = true;
      return;
    }

    const batchKeywordAdd = event.target.closest("[data-batch-keyword-add='true']");
    if (batchKeywordAdd) {
      event.preventDefault();
      addBatchKeywordDraft(batchKeywordAdd, document);
      return;
    }

    const batchKeywordRemove = event.target.closest("[data-batch-keyword-remove]");
    if (batchKeywordRemove) {
      event.preventDefault();
      removeBatchKeywordDraft(batchKeywordRemove);
      return;
    }

    const dateChoice = event.target.closest("[data-date-choice='true']");
    if (dateChoice) {
      event.preventDefault();
      setDateChoiceSelected(dateChoice, document);
      return;
    }

    const dateView = event.target.closest("[data-date-view]");
    if (dateView) {
      event.preventDefault();
      showDateView(dateView, document);
      return;
    }

    const dateClear = event.target.closest("[data-date-clear='true']");
    if (dateClear) {
      event.preventDefault();
      clearDateDraft(dateClear, document);
      return;
    }

    const clearFilter = event.target.closest("[data-clear-filter]");
    if (clearFilter) {
      event.preventDefault();
      clearFilterDraft(clearFilter, document);
      return;
    }

    const cardLink = event.target.closest(".photo-card > a");
    if (cardLink && shouldSuppressCardClick(cardLink.closest(".photo-card"))) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    if (cardLink) {
      rememberPhotoNavigationFromLink(cardLink);
      return;
    }

    const reviewNavigationLink = event.target.closest(
      "a.review-title, a.nav-button:not(.disabled)",
    );
    if (reviewNavigationLink) rememberPhotoNavigationFromLink(reviewNavigationLink);

    const toggle = event.target.closest("[data-quick-toggle]");
    if (toggle) {
      event.preventDefault();
      event.stopPropagation();
      const card = toggle.closest(".photo-card");
      setQuickEditor(card, !card.classList.contains("is-quick-open"));
      return;
    }

    const close = event.target.closest("[data-quick-close]");
    if (close) {
      event.preventDefault();
      event.stopPropagation();
      closeQuickEditor(close.closest(".photo-card"));
    }
  });

  document.addEventListener("change", (event) => {
    const batchMode = event.target.closest("input[data-batch-mode]");
    if (batchMode) {
      setBatchModeSelected(batchMode);
      return;
    }
    const batchValue = event.target.closest(".batch-value-choice input[type='radio']");
    if (batchValue) {
      setBatchValueSelected(batchValue);
      return;
    }
    const hdrMode = event.target.closest("[data-hdr-mode='true']");
    if (hdrMode) {
      updateHdrDependentControls(hdrMode);
      return;
    }
    const control = event.target.closest(".filter-choice input[type='radio']");
    if (control) setFilterChoiceSelected(control);
  });

  document.addEventListener(
    "toggle",
    (event) => closeOtherRecipeChannels(event.target),
    true,
  );

  document.addEventListener("input", (event) => {
    const dateControl = event.target.closest("[data-date-bound]");
    if (dateControl) {
      updateDateIntervalDraft(dateControl);
      return;
    }

    const control = event.target.closest("[data-filter-draft='true']");
    if (control) updatePickerDraftValue(control);
  });

  document.addEventListener("keydown", (event) => {
    const batchKeywordInput = event.target.closest?.("[data-batch-keyword-input='true']");
    if (batchKeywordInput && event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      const add = batchKeywordInput
        .closest?.("[data-batch-form='true']")
        ?.querySelector?.("[data-batch-keyword-add='true']");
      if (add) addBatchKeywordDraft(add, document);
      return;
    }
    if (event.key === "Escape") {
      const card = document.activeElement?.closest?.(".photo-card");
      if (shouldCloseQuickEditor(card, document.activeElement)) {
        event.preventDefault();
        closeQuickEditor(card);
      }
      return;
    }

    const review = document.querySelector("[data-photo-review]");
    const url = navigationUrlForEvent(event, review, document.activeElement);
    if (!url) return;

    event.preventDefault();
    const direction = event.key === "ArrowLeft" ? "previous" : "next";
    rememberPhotoNavigationForUrl(url, direction);
    review.setAttribute("aria-busy", "true");
    review.dataset.keyboardDirection = direction;
    window.location.assign(url);
  });

  document.addEventListener("submit", (event) => {
    const form = event.target.closest?.("[data-batch-form='true']");
    if (!form) return;
    const hiddenIds = form.querySelector?.("[data-batch-photo-ids='true']");
    const message = form.querySelector?.("[data-batch-form-message='true']");
    const ids = batchPhotoIds(activeBatchSelection);
    if (hiddenIds) hiddenIds.value = JSON.stringify(ids);
    if (ids.length) {
      if (message) message.textContent = "";
      return;
    }
    event.preventDefault();
    if (message) message.textContent = "Selecione pelo menos uma fotografia.";
  });

  document.addEventListener("dragstart", (event) => {
    finishCardPressContext();
    const control = event.target.closest(pressedSelector);
    if (control) release(control);
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    const indicator = event.detail.elt.closest("form")?.getAttribute("hx-indicator");
    const indicatorElement =
      indicator === "this" ? event.detail.elt : document.querySelector(indicator);
    indicatorElement?.setAttribute("aria-busy", "true");
    rememberHtmxFocus(event.detail.elt, document.activeElement, document);
  });

  document.addEventListener("htmx:beforeTransition", prepareLocalSwapTransition);

  document.addEventListener("htmx:afterSwap", () => {
    restoreHtmxFocus(document);
    initializeSpatialLayouts(document);
    initializeHdrForms(document);
    initializeBatchSelection();
  });

  document.addEventListener("htmx:afterSettle", () => {
    cleanupLocalSwapTransition();
    initializeSpatialLayouts(document);
  });

  for (const eventName of ["htmx:sendError", "htmx:swapError", "htmx:timeout", "htmx:responseError"]) {
    document.addEventListener(eventName, cleanupLocalSwapTransition);
  }

  document.addEventListener("htmx:afterRequest", () => {
    cleanupLocalSwapTransition();
    document
      .querySelectorAll('[aria-busy="true"]')
      .forEach((element) => element.setAttribute("aria-busy", "false"));
  });
})();
