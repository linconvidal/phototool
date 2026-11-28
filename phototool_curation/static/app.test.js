const test = require("node:test");
const assert = require("node:assert/strict");

const {
  isInteractiveNode,
  keyboardNavigationBlocked,
  navigationUrlForEvent,
  shouldCloseQuickEditor,
  dateRangeLabel,
  setDateChoiceSelected,
  showDateView,
  clearDateDraft,
  updateDateIntervalDraft,
  shouldSuppressCardClick,
  setFilterChoiceSelected,
  updatePickerDraftValue,
  clearFilterDraft,
  isAppliedFilterClearLink,
  setSuppressedCardClick,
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
  readBatchMode,
  writeBatchMode,
  renderBatchMode,
  normalizeBatchSelection,
  toggleBatchSelection,
  batchPhotoIds,
  readBatchSelection,
  writeBatchSelection,
  renderBatchSelection,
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
} = require("./app.js");

const passiveTarget = {
  isContentEditable: false,
  closest: () => null,
};

const interactiveTarget = (kind) => ({
  kind,
  isContentEditable: kind === "contenteditable",
  closest: () => ({ kind }),
});

const keyboardEvent = (key, overrides = {}) => ({
  key,
  target: passiveTarget,
  defaultPrevented: false,
  isComposing: false,
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
  ...overrides,
});

const review = {
  dataset: {
    previousUrl: "/photo/previous-real-id",
    nextUrl: "/photo/next-real-id",
  },
};

test("batch selection starts in explicit normal mode and persists only an explicit choice", () => {
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
  };

  assert.equal(readBatchMode(storage), false);
  assert.equal(writeBatchMode(storage, true), true);
  assert.equal(readBatchMode(storage), true);
  assert.equal(writeBatchMode(storage, false), false);
  assert.equal(readBatchMode(storage), false);
});

test("batch selectors and workspace intercept only while explicit batch mode is active", () => {
  const selector = {
    hidden: false,
    dataset: {},
    classList: makeTokenList(),
    setAttribute() {},
  };
  const workspace = { hidden: false };
  const label = { textContent: "" };
  const count = { textContent: "" };
  const modeToggle = {
    attrs: {},
    classList: makeTokenList(),
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    querySelector(selectorName) {
      if (selectorName === ".batch-mode-label") return label;
      if (selectorName === "[data-batch-mode-count='true']") return count;
      return null;
    },
  };
  const documentClasses = makeTokenList();
  const root = {
    documentElement: { classList: documentClasses, dataset: {} },
    querySelectorAll(selectorName) {
      if (selectorName === "[data-batch-mode-toggle='true']") return [modeToggle];
      if (selectorName === "[data-batch-toggle='true']") return [selector];
      if (selectorName === "[data-batch-workspace='true']") return [workspace];
      return [];
    },
  };
  const selection = [{ id: "a".repeat(24), name: "PANO.JPG" }];

  assert.equal(renderBatchMode(root, false, selection), false);
  assert.equal(selector.hidden, true);
  assert.equal(workspace.hidden, true);
  assert.equal(modeToggle.attrs["aria-pressed"], "false");

  assert.equal(renderBatchMode(root, true, selection), true);
  assert.equal(selector.hidden, false);
  assert.equal(workspace.hidden, false);
  assert.equal(modeToggle.attrs["aria-pressed"], "true");
  assert.equal(label.textContent, "Concluir");
  assert.equal(count.textContent, "1");
});

const batchEntry = (index) => ({
  id: index.toString(16).padStart(24, "0"),
  name: `IMG_${String(index).padStart(4, "0")}.JPG`,
});

const batchEntries = (count) =>
  Array.from({ length: count }, (_unused, index) => batchEntry(index));

test("batch selection keeps every selected photograph above one hundred", () => {
  const selection = batchEntries(250);

  const normalized = normalizeBatchSelection(selection);

  assert.equal(normalized.length, 250);
  assert.deepEqual(
    normalized.map((item) => item.id),
    selection.map((item) => item.id),
  );
  assert.equal(batchPhotoIds(selection).length, 250);
});

test("batch selection restored from session storage keeps every photograph", () => {
  const stored = JSON.stringify(batchEntries(250));
  const storage = { getItem: () => stored, setItem: () => {} };

  const restored = readBatchSelection(storage);
  let persisted = "";
  const written = writeBatchSelection(
    { setItem: (_key, value) => { persisted = value; } },
    restored,
  );

  assert.equal(restored.length, 250);
  assert.equal(written.length, 250);
  assert.equal(JSON.parse(persisted).length, 250);
});

test("batch selection toggling grows past one hundred and still removes", () => {
  let selection = [];
  for (const item of batchEntries(250)) {
    selection = toggleBatchSelection(selection, item);
  }

  const removed = toggleBatchSelection(selection, selection[137]);
  const restored = toggleBatchSelection(removed, selection[137]);

  assert.equal(selection.length, 250);
  assert.equal(removed.length, 249);
  assert.equal(removed.some((entry) => entry.id === selection[137].id), false);
  assert.equal(restored.length, 250);
  assert.equal(restored[restored.length - 1].id, selection[137].id);
  assert.deepEqual(
    restored.map((entry) => entry.id).sort(),
    selection.map((entry) => entry.id).sort(),
  );
});

test("batch workspace counter and payload reflect the real selection size", () => {
  const count = { textContent: "0" };
  const countLabel = { textContent: "selecionadas" };
  const hiddenIds = { value: "" };
  const list = {
    children: [],
    replaceChildren() {
      this.children = [];
    },
    append(child) {
      this.children.push(child);
    },
  };
  const workspace = {
    hidden: true,
    querySelector(selectorName) {
      if (selectorName === "[data-batch-count='true']") return count;
      if (selectorName === "[data-batch-count-label='true']") return countLabel;
      if (selectorName === "[data-batch-photo-ids='true']") return hiddenIds;
      if (selectorName === "[data-batch-selected-list='true']") return list;
      return null;
    },
  };
  const root = {
    querySelectorAll: (selectorName) =>
      selectorName === "[data-batch-workspace='true']" ? [workspace] : [],
    createElement: (tag) => ({
      tag,
      dataset: {},
      setAttribute() {},
      append() {},
    }),
  };
  const selection = batchEntries(250);

  const rendered = renderBatchSelection(root, selection);

  assert.equal(rendered.length, 250);
  assert.equal(count.textContent, "250");
  assert.equal(countLabel.textContent, "selecionadas");
  assert.equal(workspace.hidden, false);
  assert.equal(list.children.length, 250);
  assert.deepEqual(
    JSON.parse(hiddenIds.value),
    selection.map((item) => item.id),
  );
});

test("detail sizing ignores pinch-only visual viewport shrink", () => {
  const viewport = { innerHeight: 844, visualViewport: { height: 390, scale: 2 } };
  const documentElement = { clientHeight: 844 };

  assert.equal(layoutViewportHeight(viewport, documentElement), 844);
  assert.equal(layoutViewportHeight({ innerHeight: 700 }, {}), 700);
});

test("ArrowLeft and ArrowRight select the indexed neighbor URLs", () => {
  assert.equal(
    navigationUrlForEvent(keyboardEvent("ArrowLeft"), review),
    "/photo/previous-real-id",
  );
  assert.equal(
    navigationUrlForEvent(keyboardEvent("ArrowRight"), review),
    "/photo/next-real-id",
  );
});

test("missing neighbors stop at the real index boundaries", () => {
  assert.equal(
    navigationUrlForEvent(keyboardEvent("ArrowLeft"), { dataset: {} }),
    null,
  );
  assert.equal(
    navigationUrlForEvent(keyboardEvent("ArrowRight"), { dataset: {} }),
    null,
  );
});

test("modified, composing, handled, and unrelated key events are ignored", () => {
  for (const modifier of ["altKey", "ctrlKey", "metaKey", "shiftKey"]) {
    assert.equal(
      navigationUrlForEvent(
        keyboardEvent("ArrowRight", { [modifier]: true }),
        review,
      ),
      null,
      modifier,
    );
  }
  assert.equal(
    navigationUrlForEvent(
      keyboardEvent("ArrowRight", { isComposing: true }),
      review,
    ),
    null,
  );
  assert.equal(
    navigationUrlForEvent(
      keyboardEvent("ArrowRight", { defaultPrevented: true }),
      review,
    ),
    null,
  );
  assert.equal(navigationUrlForEvent(keyboardEvent("Enter"), review), null);
});

test("buttons and editable controls never trigger detail navigation", () => {
  for (const kind of [
    "button",
    "input",
    "select",
    "textarea",
    "contenteditable",
  ]) {
    const target = interactiveTarget(kind);
    const event = keyboardEvent("ArrowRight", { target });
    assert.equal(isInteractiveNode(target), true, kind);
    assert.equal(keyboardNavigationBlocked(event), true, kind);
    assert.equal(navigationUrlForEvent(event, review), null, kind);
  }
});

test("an editable active element blocks navigation even when the event target is body", () => {
  const event = keyboardEvent("ArrowLeft");
  const activeInput = interactiveTarget("input");

  assert.equal(keyboardNavigationBlocked(event, activeInput), true);
  assert.equal(navigationUrlForEvent(event, review, activeInput), null);
});

test("Escape can close an explicitly opened editor while focus remains on its toggle", () => {
  const toggle = { kind: "toggle" };
  const card = {
    classList: { contains: (name) => name === "is-quick-open" },
    querySelector: () => ({ contains: () => false }),
  };

  assert.equal(shouldCloseQuickEditor(card, toggle), true);
});

test("Escape can close a focus-disclosed editor without an explicit open class", () => {
  const activeButton = { kind: "quick-action" };
  const card = {
    classList: { contains: () => false },
    querySelector: () => ({ contains: (active) => active === activeButton }),
  };

  assert.equal(shouldCloseQuickEditor(card, activeButton), true);
  assert.equal(shouldCloseQuickEditor(null, activeButton), false);
});

test("filter choice selection keeps exactly one active option", () => {
  const makeChoice = () => {
    const state = new Set();
    return {
      dataset: {},
      classList: {
        toggle: (name, enabled) => (enabled ? state.add(name) : state.delete(name)),
        contains: (name) => state.has(name),
      },
    };
  };
  const first = makeChoice();
  const second = makeChoice();
  const choices = [first, second];
  const group = { querySelectorAll: () => choices };
  first.closest = (selector) => (selector === ".filter-choice-grid" ? group : null);
  second.closest = (selector) => (selector === ".filter-choice-grid" ? group : null);
  const control = { closest: () => second };

  assert.equal(setFilterChoiceSelected(control), true);
  assert.equal(first.classList.contains("is-active"), false);
  assert.equal(first.dataset.selected, "false");
  assert.equal(second.classList.contains("is-active"), true);
  assert.equal(second.dataset.selected, "true");
});

test("picker draft updates locally and clears without submitting", () => {
  const value = { textContent: "Fujifilm X-T5" };
  const popover = { querySelector: () => value };
  const control = {
    value: "XF 23mm F2",
    dataset: { emptyLabel: "Todas as lentes" },
    closest: () => popover,
    focus: () => {},
  };
  const button = { dataset: { clearFilter: "lens-filter-input" } };
  const root = { getElementById: () => control };

  assert.equal(updatePickerDraftValue(control), true);
  assert.equal(value.textContent, "XF 23mm F2");
  assert.equal(clearFilterDraft(button, root), true);
  assert.equal(control.value, "");
  assert.equal(value.textContent, "Todas as lentes");
});

const makeTokenList = () => {
  const state = new Set();
  return {
    add: (name) => state.add(name),
    remove: (name) => state.delete(name),
    toggle: (name, enabled) => (enabled ? state.add(name) : state.delete(name)),
    contains: (name) => state.has(name),
  };
};

const makeDateElement = (dataset = {}) => ({
  dataset: { ...dataset },
  attrs: {},
  textContent: "",
  value: "",
  classList: makeTokenList(),
  setAttribute(name, value) {
    this.attrs[name] = String(value);
    if (name === "hidden") this.hidden = true;
  },
  removeAttribute(name) {
    delete this.attrs[name];
    if (name === "hidden") this.hidden = false;
  },
  focus() {},
});

const makeDateRoot = () => {
  const root = makeDateElement();
  const start = makeDateElement({ dateBound: "start" });
  const end = makeDateElement({ dateBound: "end" });
  const labels = [makeDateElement(), makeDateElement()];
  const yearCrumb = makeDateElement({ dateCrumb: "year" });
  const monthCrumb = makeDateElement({ dateCrumb: "month" });
  const dayCrumb = makeDateElement({ dateCrumb: "day" });
  const yearChoice = makeDateElement({
    dateLevel: "year",
    dateYear: "2026",
    dateMonth: "",
    dateDay: "",
    dateStart: "2026-01-01",
    dateEnd: "2026-12-31",
  });
  const monthChoice = makeDateElement({
    dateLevel: "month",
    dateYear: "2026",
    dateMonth: "7",
    dateDay: "",
    dateStart: "2026-07-01",
    dateEnd: "2026-07-31",
  });
  const dayChoice = makeDateElement({
    dateLevel: "day",
    dateYear: "2026",
    dateMonth: "7",
    dateDay: "14",
    dateStart: "2026-07-14",
    dateEnd: "2026-07-14",
  });
  const yearPanel = makeDateElement({ dateLevelPanel: "year" });
  const monthPanel = makeDateElement({ dateLevelPanel: "month", dateYear: "2026" });
  const dayPanel = makeDateElement({
    dateLevelPanel: "day",
    dateYear: "2026",
    dateMonth: "7",
  });
  const choices = [yearChoice, monthChoice, dayChoice];
  const panels = [yearPanel, monthPanel, dayPanel];
  for (const choice of choices) choice.closest = () => root;
  root.querySelectorAll = (selector) => {
    if (selector === "[data-date-choice='true']") return choices;
    if (selector === "[data-date-level-panel]") return panels;
    if (selector === ".date-current-range") return labels;
    return [];
  };
  root.querySelector = (selector) => {
    if (selector === "[data-date-bound='start']") return start;
    if (selector === "[data-date-bound='end']") return end;
    if (selector === "[data-date-crumb='year']") return yearCrumb;
    if (selector === "[data-date-crumb='month']") return monthCrumb;
    if (selector === "[data-date-crumb='day']") return dayCrumb;
    return null;
  };
  return {
    root,
    start,
    end,
    labels,
    crumbs: { yearCrumb, monthCrumb, dayCrumb },
    choices: { yearChoice, monthChoice, dayChoice },
    panels: { yearPanel, monthPanel, dayPanel },
  };
};

test("date drilldown writes only start/end and advances without navigation", () => {
  const fixture = makeDateRoot();

  assert.equal(dateRangeLabel("2026-01-01", "2026-12-31"), "2026-01-01 – 2026-12-31");
  assert.equal(setDateChoiceSelected(fixture.choices.yearChoice, fixture.root), true);
  assert.equal(fixture.start.value, "2026-01-01");
  assert.equal(fixture.end.value, "2026-12-31");
  assert.equal(fixture.labels[0].textContent, "2026-01-01 – 2026-12-31");
  assert.equal(fixture.choices.yearChoice.classList.contains("is-active"), true);
  assert.equal(fixture.choices.monthChoice.classList.contains("is-active"), false);
  assert.equal(fixture.panels.yearPanel.hidden, true);
  assert.equal(fixture.panels.monthPanel.hidden, false);
  assert.equal(fixture.crumbs.yearCrumb.textContent, "2026");

  assert.equal(setDateChoiceSelected(fixture.choices.monthChoice, fixture.root), true);
  assert.equal(fixture.start.value, "2026-07-01");
  assert.equal(fixture.end.value, "2026-07-31");
  assert.equal(fixture.choices.monthChoice.classList.contains("is-active"), true);
  assert.equal(fixture.choices.dayChoice.classList.contains("is-active"), false);
  assert.equal(fixture.panels.monthPanel.hidden, true);
  assert.equal(fixture.panels.dayPanel.hidden, false);
  assert.equal(fixture.crumbs.monthCrumb.textContent, "jul");

  assert.equal(setDateChoiceSelected(fixture.choices.dayChoice, fixture.root), true);
  assert.equal(fixture.start.value, "2026-07-14");
  assert.equal(fixture.end.value, "2026-07-14");
  assert.equal(fixture.choices.dayChoice.classList.contains("is-active"), true);
  assert.equal(fixture.crumbs.dayCrumb.textContent, "14");
});

test("date drilldown breadcrumb and clear remain local drafts", () => {
  const fixture = makeDateRoot();
  const clear = { closest: () => fixture.root };
  const yearView = { dataset: { dateView: "year" }, closest: () => fixture.root };

  setDateChoiceSelected(fixture.choices.dayChoice, fixture.root);
  assert.equal(showDateView(yearView, fixture.root), true);
  assert.equal(fixture.panels.yearPanel.hidden, false);
  assert.equal(clearDateDraft(clear, fixture.root), true);
  assert.equal(fixture.start.value, "");
  assert.equal(fixture.end.value, "");
  assert.equal(fixture.labels[0].textContent, "Todo o arquivo");
  assert.equal(fixture.choices.yearChoice.classList.contains("is-active"), false);
  assert.equal(fixture.crumbs.yearCrumb.hidden, true);

  fixture.start.value = "2026-02-01";
  fixture.end.value = "2026-02-28";
  assert.equal(updateDateIntervalDraft(fixture.start), false);
  fixture.start.closest = () => fixture.root;
  assert.equal(updateDateIntervalDraft(fixture.start), true);
  assert.equal(fixture.labels[0].textContent, "2026-02-01 – 2026-02-28");
});

test("applied filter chip is an href-driven clear link, not a draft control", () => {
  const appliedLink = { href: "/?start=2026-07-12&end=2026-07-12" };
  const iconInsideAppliedLink = {
    closest: (selector) =>
      selector === "a.active-filter-chip[data-applied-clear-query]" ? appliedLink : null,
  };
  const draftButton = { closest: () => null };

  assert.equal(isAppliedFilterClearLink(iconInsideAppliedLink), true);
  assert.equal(isAppliedFilterClearLink(draftButton), false);
});

test("card click suppression is single-use and expires", () => {
  const card = { id: "photo-card-a" };
  const other = { id: "photo-card-b" };

  setSuppressedCardClick(card, 1000);

  assert.equal(shouldSuppressCardClick(other, 1100), false);
  assert.equal(shouldSuppressCardClick(card, 1100), false);

  setSuppressedCardClick(card, 2000);

  assert.equal(shouldSuppressCardClick(card, 2100), true);
  assert.equal(shouldSuppressCardClick(card, 2100), false);

  setSuppressedCardClick(card, 3000);

  assert.equal(shouldSuppressCardClick(card, 4601), false);
});

test("masonry layout chooses the shortest column without overlap or fillable gaps", () => {
  const metrics = masonryColumnMetrics(620, 10, 190, 4);
  assert.equal(metrics.columns, 3);
  assert.equal(Math.round(metrics.columnWidth), 200);

  const layout = computeMasonryPositions([300, 120, 220, 160, 180, 90], metrics);
  assert.deepEqual(
    layout.positions.map((position) => position.column),
    [0, 1, 2, 1, 2, 1],
  );

  const boxes = layout.positions.map((position) => ({
    left: position.x,
    right: position.x + position.width,
    top: position.y,
    bottom: position.y + position.height,
  }));
  for (let first = 0; first < boxes.length; first += 1) {
    for (let second = first + 1; second < boxes.length; second += 1) {
      const separated =
        boxes[first].right <= boxes[second].left ||
        boxes[second].right <= boxes[first].left ||
        boxes[first].bottom <= boxes[second].top ||
        boxes[second].bottom <= boxes[first].top;
      assert.equal(separated, true, `boxes ${first} and ${second} overlap`);
    }
  }

  const columnBottoms = Array.from({ length: metrics.columns }, () => 0);
  for (const position of layout.positions) {
    const nextAvailable = Math.min(...columnBottoms);
    assert.ok(position.y - nextAvailable <= metrics.gap, "card skipped a fillable vertical hole");
    columnBottoms[position.column] = position.y + position.height + metrics.gap;
  }
  assert.equal(layout.height, Math.max(...columnBottoms) - metrics.gap);
});

test("masonry layout bounds column count and computes container height", () => {
  const narrow = computeMasonryLayout([100, 80], 120, 8, 180, 6);
  assert.equal(narrow.columns, 1);
  assert.equal(narrow.height, 188);

  const wide = computeMasonryLayout([100, 80, 60, 40, 20], 2000, 8, 160, 5);
  assert.equal(wide.columns, 5);
  assert.equal(wide.positions.length, 5);
  assert.equal(wide.height, 100);
});

test("review image sizing uses full width until the viewport height is limiting", () => {
  const landscape = measureReviewImageSize(3 / 2, 900, 800, 80);
  assert.equal(landscape.heightLimited, false);
  assert.equal(landscape.width, 900);
  assert.equal(Math.round(landscape.height), 600);

  const portrait = measureReviewImageSize(2 / 3, 900, 800, 80);
  assert.equal(portrait.heightLimited, true);
  assert.equal(portrait.height, 720);
  assert.equal(Math.round(portrait.width), 480);

  const panorama = measureReviewImageSize(3, 900, 800, 80);
  assert.equal(panorama.heightLimited, false);
  assert.equal(panorama.width, 900);
  assert.equal(panorama.height, 300);
});

test("view transition feature detection is explicit and reduced motion skips enhancements", () => {
  assert.equal(
    supportsCrossDocumentViewTransitions({ onpageswap: null, onpagereveal: null, navigation: {} }),
    true,
  );
  assert.equal(supportsCrossDocumentViewTransitions({ onpageswap: null }), false);
  assert.equal(supportsSameDocumentViewTransitions({ startViewTransition: () => {} }), true);
  assert.equal(supportsSameDocumentViewTransitions({}), false);

  const transitionTypes = [];
  const typedTransition = { types: { add: (type) => transitionTypes.push(type) } };
  assert.equal(supportsViewTransitionTypes(typedTransition), true);
  assert.equal(addViewTransitionType(typedTransition, "photo-next"), true);
  assert.deepEqual(transitionTypes, ["photo-next"]);
  assert.equal(addViewTransitionType({}, "photo-next"), false);
  assert.equal(
    supportsViewTransitionTypeSelector({ CSS: { supports: (query) => query.includes("photo-next") } }),
    true,
  );
  assert.equal(supportsViewTransitionTypeSelector({ CSS: { supports: () => false } }), false);

  assert.equal(prefersReducedMotion({ matchMedia: () => ({ matches: true }) }), true);
  assert.equal(shouldSkipViewTransition({ matchMedia: () => ({ matches: true }) }), true);
  assert.equal(shouldSkipViewTransition({ matchMedia: () => ({ matches: false }) }), false);
});

test("photo navigation classification preserves normal fallback for unrelated routes", () => {
  assert.equal(photoIdFromPathname("/photo/abc123"), "abc123");
  assert.equal(photoIdFromPathname("/settings"), null);

  assert.deepEqual(
    classifyPhotoTransitionNavigation(
      "http://phototool.local/?q=fuji",
      "http://phototool.local/photo/aaa?q=fuji",
    ),
    { kind: "gallery-to-detail", photoId: "aaa" },
  );
  assert.deepEqual(
    classifyPhotoTransitionNavigation(
      "http://phototool.local/photo/aaa?q=fuji",
      "http://phototool.local/?q=fuji",
    ),
    { kind: "detail-to-gallery", photoId: "aaa" },
  );
  assert.deepEqual(
    classifyPhotoTransitionNavigation(
      "http://phototool.local/photo/aaa",
      "http://phototool.local/photo/bbb",
      { direction: "next" },
    ),
    { kind: "detail-step", fromPhotoId: "aaa", toPhotoId: "bbb", direction: "next" },
  );
  assert.equal(
    classifyPhotoTransitionNavigation(
      "http://phototool.local/",
      "http://phototool.local/settings",
    ),
    null,
  );
  assert.equal(
    classifyPhotoTransitionNavigation(
      "http://phototool.local/",
      "http://other.local/photo/aaa",
    ),
    null,
  );
});

test("view transition names are applied only to the active photograph and cleaned", () => {
  const makeElement = (photoId) => ({ dataset: { photoId }, style: {} });
  const first = makeElement("first");
  const active = makeElement("active");
  const third = makeElement("third");
  const htmlClasses = makeTokenList();
  htmlClasses.toggle("is-review-controls-transition", true);
  const root = {
    documentElement: { classList: htmlClasses },
    querySelectorAll: () => [first, active, third],
  };

  assert.equal(applyPhotoTransitionName(root, "active"), active);
  assert.equal(first.style.viewTransitionName, undefined);
  assert.equal(active.style.viewTransitionName, "active-photo");
  assert.equal(active.dataset.viewTransitionActive, "true");
  assert.equal(third.style.viewTransitionName, undefined);

  assert.equal(applyPhotoTransitionName(root, "third"), third);
  assert.equal(active.style.viewTransitionName, "");
  assert.equal(active.dataset.viewTransitionActive, undefined);
  assert.equal(third.style.viewTransitionName, "active-photo");

  cleanupViewTransitionState(root);
  assert.equal(third.style.viewTransitionName, "");
  assert.equal(third.dataset.viewTransitionActive, undefined);
  assert.equal(htmlClasses.contains("is-review-controls-transition"), false);
});

test("detail step transition type is directional only when the typed API exists", () => {
  assert.equal(viewTransitionTypeForDirection("next"), "photo-next");
  assert.equal(viewTransitionTypeForDirection("previous"), "photo-previous");
  assert.equal(viewTransitionTypeForDirection("unknown"), null);
});

test("HDR mode progressively enables and disables dependent controls", () => {
  const controls = [{ disabled: true }, { disabled: true }];
  const form = { querySelectorAll: () => controls };
  const mode = {
    value: "0",
    disabled: false,
    closest: () => form,
  };
  const root = { querySelectorAll: () => [mode] };

  assert.equal(initializeHdrForms(root), undefined);
  assert.deepEqual(controls.map((control) => control.disabled), [true, true]);

  mode.value = "1";
  assert.equal(updateHdrDependentControls(mode), true);
  assert.deepEqual(controls.map((control) => control.disabled), [false, false]);

  mode.disabled = true;
  assert.equal(updateHdrDependentControls(mode), false);
  assert.deepEqual(controls.map((control) => control.disabled), [true, true]);
});

test("opening one recipe channel closes the other progressive disclosures", () => {
  const sibling = { open: true };
  const recipe = { querySelectorAll: () => [opened, sibling] };
  const opened = {
    open: true,
    matches: (selector) => selector === "[data-recipe-channel]",
    closest: () => recipe,
  };

  assert.equal(closeOtherRecipeChannels(opened), 1);
  assert.equal(opened.open, true);
  assert.equal(sibling.open, false);
  assert.equal(closeOtherRecipeChannels({ open: false }), 0);
});

test("recipe HTMX replacement restores the stable submit-button focus", () => {
  const focusCalls = [];
  const replacementButton = {
    focus: (options) => focusCalls.push(options),
  };
  const documentObject = {
    documentElement: { dataset: {} },
    getElementById: (id) => (id === "recipe-hdr-submit" ? replacementButton : null),
  };

  assert.equal(
    rememberHtmxFocus(
      { id: "recipe-panel" },
      { id: "recipe-hdr-submit" },
      documentObject,
    ),
    "recipe-hdr-submit",
  );
  assert.equal(documentObject.documentElement.dataset.restoreFocus, "recipe-hdr-submit");
  assert.equal(restoreHtmxFocus(documentObject), true);
  assert.deepEqual(focusCalls, [{ preventScroll: true }]);
  assert.equal(documentObject.documentElement.dataset.restoreFocus, undefined);
  assert.equal(restoreHtmxFocus(documentObject), false);
});
