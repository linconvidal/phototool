const test = require("node:test");
const assert = require("node:assert/strict");

const {
  isInteractiveNode,
  keyboardNavigationBlocked,
  navigationUrlForEvent,
  shouldCloseQuickEditor,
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
