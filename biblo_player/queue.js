"use strict";

// Keep the DOM order and pointer capture stable during a drag. Only the drop
// edits the shared queue. The shelf cancels before replacing any of the rows.
function queueControls(list, move) {
  let drag;
  const grip = '[data-action="move"]:enabled';

  list.addEventListener("keydown", event => {
    if (drag || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        !event.target.matches(grip)) return;
    const row = event.target.closest("li"), index = Array.from(list.children).indexOf(row);
    const last = list.children.length - 1;
    const target = {ArrowUp:index - 1, ArrowDown:index + 1, Home:0, End:last}[event.key];
    if (target === undefined) return;
    event.preventDefault();
    if (target >= 0 && target <= last && target !== index) move(row.dataset.id, target);
  });

  function cancel() {
    if (!drag) return;
    const {handle, pointer, rows, row, frame} = drag;
    drag = null;
    cancelAnimationFrame(frame);
    if (handle.hasPointerCapture(pointer)) handle.releasePointerCapture(pointer);
    list.classList.remove("dragging");
    row.classList.remove("lifted");
    for (const item of rows) item.style.transform = "";
  }

  list.addEventListener("contextmenu", event => {
    if (drag || event.target.closest(grip)) event.preventDefault();
  });

  list.addEventListener("pointerdown", event => {
    const handle = event.target.closest(grip);
    if (!handle || drag || !event.isPrimary || event.button !== 0) return;
    const rows = Array.from(list.children), row = handle.closest("li"), from = rows.indexOf(row);
    handle.setPointerCapture(event.pointerId);
    drag = {handle, pointer:event.pointerId, row, rows, from, to:from,
      start:event.clientY, scroll:scrollY, boxes:rows.map(item => item.getBoundingClientRect())};
  });

  function preview() {
    const {row, rows, boxes, from, y} = drag;
    drag.lastScroll = scrollY;
    const box = boxes[from], scrolled = scrollY - drag.scroll;
    // The pointer determines the drop. Keep the preview in view without
    // pushing a partially covered row away from the finger on pickup.
    const delta = y - drag.start + scrolled;
    const top = document.querySelector("nav").getBoundingClientRect().bottom + 3;
    const bottom = innerHeight - document.querySelector("footer").offsetHeight - 3;
    const min = Math.min(0, top - box.top), max = Math.max(0, bottom - box.bottom);
    const visual = Math.max(min, Math.min(y - drag.start, max)) + scrolled;
    const offset = Math.max(boxes[0].top - box.top, Math.min(visual, boxes.at(-1).bottom - box.bottom));
    row.style.transform = "translateY(" + offset + "px)";

    cancelAnimationFrame(drag.frame);
    const edge = Math.min(44, Math.max(0, bottom - top) / 3);
    const distance = y - Math.max(top + edge, Math.min(y, bottom - edge));
    if (distance) drag.frame = requestAnimationFrame(() => {
      const before = scrollY;
      window.scrollBy(0, Math.sign(distance) * Math.min(10, Math.ceil(Math.abs(distance) / 4)));
      if (scrollY !== before) preview();
    });

    // Measure against the original rows, including titles wrapping over several lines.
    let to = from;
    const midpoint = index => boxes[index].top + boxes[index].height / 2;
    if (delta < 0) {
      while (to > 0 && box.top + delta < midpoint(to - 1)) to--;
    } else {
      while (to < rows.length - 1 && box.bottom + delta > midpoint(to + 1)) to++;
    }
    if (to === drag.to) return;
    drag.to = to;
    rows.forEach((item, index) => {
      if (index === from) return;
      const shift = index >= to && index < from ? box.height : index <= to && index > from ? -box.height : 0;
      item.style.transform = shift ? "translateY(" + shift + "px)" : "";
    });
  }

  list.addEventListener("pointermove", event => {
    if (event.pointerId !== drag?.pointer) return;
    if (drag.y === undefined) {
      if (Math.abs(event.clientY - drag.start) < 4) return;
      list.classList.add("dragging");
      drag.row.classList.add("lifted");
    }
    drag.y = event.clientY;
    preview();
  });

  window.addEventListener("scroll", () => {
    if (drag?.y !== undefined && drag.lastScroll !== scrollY) preview();
  }, {passive:true});

  list.addEventListener("pointerup", event => {
    if (event.pointerId !== drag?.pointer) return;
    if (drag.y !== undefined) {
      drag.y = event.clientY;
      preview();
    }
    const {row, from, to} = drag;
    cancel();
    if (from !== to) move(row.dataset.id, to);
  });
  for (const type of ["pointercancel", "lostpointercapture"]) {
    list.addEventListener(type, event => {
      if (event.pointerId === drag?.pointer) cancel();
    });
  }
  for (const type of ["blur", "resize", "pagehide"]) window.addEventListener(type, cancel);
  document.addEventListener("visibilitychange", cancel);
  document.addEventListener("keydown", event => { if (event.key === "Escape") cancel(); });
  return cancel;
}
