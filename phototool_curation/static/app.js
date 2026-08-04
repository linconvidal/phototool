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

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isInteractiveNode,
      keyboardNavigationBlocked,
      navigationUrlForEvent,
      shouldCloseQuickEditor,
    };
  }

  if (typeof document === "undefined") return;

  const release = (control) => control.classList.remove("is-pressed");

  const setQuickEditor = (card, open) => {
    if (!card) return;
    card.classList.toggle("is-quick-open", open);
    card.dataset.editorOpen = open ? "true" : "false";
    card
      .querySelector("[data-quick-toggle]")
      ?.setAttribute("aria-expanded", open ? "true" : "false");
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
    },
    { passive: true },
  );

  document.addEventListener("click", (event) => {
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

  document.addEventListener("keydown", (event) => {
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
    review.setAttribute("aria-busy", "true");
    review.dataset.keyboardDirection = event.key === "ArrowLeft" ? "previous" : "next";
    window.location.assign(url);
  });

  document.addEventListener("dragstart", (event) => {
    const control = event.target.closest(pressedSelector);
    if (control) release(control);
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    const indicator = event.detail.elt.closest("form")?.getAttribute("hx-indicator");
    const indicatorElement =
      indicator === "this" ? event.detail.elt : document.querySelector(indicator);
    indicatorElement?.setAttribute("aria-busy", "true");
    if (event.detail.elt.id) document.documentElement.dataset.restoreFocus = event.detail.elt.id;
    const focused = document.activeElement;
    if (focused?.id) document.documentElement.dataset.restoreFocus = focused.id;
  });

  document.addEventListener("htmx:afterSwap", () => {
    const id = document.documentElement.dataset.restoreFocus;
    if (!id) return;
    document.getElementById(id)?.focus({ preventScroll: true });
    delete document.documentElement.dataset.restoreFocus;
  });

  document.addEventListener("htmx:afterRequest", () => {
    document
      .querySelectorAll('[aria-busy="true"]')
      .forEach((element) => element.setAttribute("aria-busy", "false"));
  });
})();
