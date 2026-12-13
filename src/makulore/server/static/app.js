(function () {
  "use strict";

  // Delegated form confirmation in capture phase (cannot be blocked by stopPropagation)
  document.addEventListener(
    "submit",
    function (ev) {
      var form = ev.target;
      if (!form || !form.getAttribute) return;
      var msg = form.getAttribute("data-confirm");
      if (msg && !window.confirm(msg)) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
      }
    },
    true
  );

  // Table live filter scoped to its enclosing .card
  window.filterManageTable = function (inputEl) {
    var needle = (inputEl.value || "").trim().toLowerCase();
    var scope = inputEl.closest ? (inputEl.closest(".card") || document) : document;
    var rows = scope.querySelectorAll("tbody tr.data-row");
    var visible = 0;
    rows.forEach(function (row) {
      var hay = (row.getAttribute("data-filter") || "").toLowerCase();
      var match = !needle || hay.indexOf(needle) !== -1;
      row.style.display = match ? "" : "none";
      if (!match && row.getAttribute("data-quick-id")) {
        var qRow = document.getElementById(row.getAttribute("data-quick-id"));
        if (qRow) qRow.hidden = true;
      }
      if (match) visible += 1;
    });
    var emptyRow = scope.querySelector(".no-filter-matches");
    if (emptyRow) {
      emptyRow.hidden = visible > 0 || rows.length === 0;
    }
  };

  function toggleQuickPanel(id, allSelector, inputSelector, openParentDetails) {
    var target = document.getElementById(id);
    if (!target) return;
    var willOpen = target.hidden;
    document.querySelectorAll(allSelector).forEach(function (el) {
      el.hidden = true;
    });
    target.hidden = !willOpen;
    if (willOpen) {
      if (openParentDetails && target.closest) {
        var details = target.closest("details");
        if (details) details.open = true;
      }
      var input = target.querySelector(inputSelector);
      if (input) {
        input.focus();
        input.select();
      }
    }
  }

  window.toggleQuickAdd = function (rowId) {
    toggleQuickPanel(rowId, "tr.quick-add-row", "input.quick-add-input", false);
  };

  window.closeQuickAdd = function (rowId) {
    var target = document.getElementById(rowId);
    if (target) target.hidden = true;
  };

  window.toggleTreeQuick = function (id) {
    toggleQuickPanel(id, ".tree-quick-item", "input.tree-quick-input", true);
  };

  window.closeTreeQuick = function (id) {
    var target = document.getElementById(id);
    if (target) target.hidden = true;
  };

  // Close quick-add panels on Escape
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var treeItem = ev.target && ev.target.closest ? ev.target.closest(".tree-quick-item") : null;
    if (treeItem) treeItem.hidden = true;
    var tableRow = ev.target && ev.target.closest ? ev.target.closest("tr.quick-add-row") : null;
    if (tableRow) tableRow.hidden = true;
  });

  // One-time API token clipboard copy with CSS icon swap and timer cleanup
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
    } catch (_err) {
      // Ignore copy errors in restricted environments
    } finally {
      document.body.removeChild(ta);
    }
  }

  function markCopied(btn) {
    if (btn._copyTimer) clearTimeout(btn._copyTimer);
    btn.classList.add("copied");
    btn.title = "Copied!";
    btn._copyTimer = setTimeout(function () {
      btn.classList.remove("copied");
      btn.title = "Copy full token";
      btn._copyTimer = null;
    }, 1500);
  }

  window.copyTokenText = function (btn) {
    var text = btn.getAttribute("data-copy-text") || "";
    if (!text) return;
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(
        function () {
          markCopied(btn);
        },
        function () {
          fallbackCopy(text);
          markCopied(btn);
        }
      );
    } else {
      fallbackCopy(text);
      markCopied(btn);
    }
  };

  // Sidebar live FTS5 search
  (function initSidebarSearch() {
    var searchInput = document.getElementById("sidebar-search-input");
    var resultsBox = document.getElementById("sidebar-search-results");
    if (!searchInput || !resultsBox) return;

    var timer = null;
    var controller = null;

    function esc(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function hideResults() {
      resultsBox.hidden = true;
      resultsBox.innerHTML = "";
    }

    function renderHits(q, hits) {
      if (!hits || hits.length === 0) {
        resultsBox.innerHTML =
          '<div class="live-search-item" style="color:var(--muted);">No matches for "' +
          esc(q) +
          '"</div>';
        resultsBox.hidden = false;
        return;
      }
      var html = hits
        .map(function (h) {
          var label = esc(h.title_path || h.entity_id);
          var heading = h.heading_path ? " &rsaquo; " + esc(h.heading_path) : "";
          var snip = h.snippet ? '<div class="live-search-snippet">' + h.snippet + "</div>" : "";
          return (
            '<a class="live-search-item" href="' +
            esc(h.url) +
            '">' +
            '<div><span class="badge">' +
            esc(h.entity_type) +
            "</span> <strong>" +
            label +
            "</strong>" +
            heading +
            "</div>" +
            snip +
            "</a>"
          );
        })
        .join("");
      html +=
        '<a class="live-search-footer" href="/search?q=' +
        encodeURIComponent(q) +
        '">View all results &rarr;</a>';
      resultsBox.innerHTML = html;
      resultsBox.hidden = false;
    }

    searchInput.addEventListener("input", function () {
      var q = (searchInput.value || "").trim();
      if (timer) clearTimeout(timer);
      if (q.length < 2) {
        if (controller) controller.abort();
        hideResults();
        return;
      }
      timer = setTimeout(function () {
        if (controller) controller.abort();
        controller = new AbortController();
        fetch("/api/v1/search?q=" + encodeURIComponent(q) + "&limit=12", {
          signal: controller.signal,
        })
          .then(function (res) {
            if (!res.ok) throw new Error("Search failed");
            return res.json();
          })
          .then(function (hits) {
            renderHits(q, hits);
          })
          .catch(function (err) {
            if (err && err.name === "AbortError") return;
            hideResults();
          });
      }, 250);
    });

    searchInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        hideResults();
      }
    });

    document.addEventListener("click", function (ev) {
      var wrap = searchInput.closest ? searchInput.closest(".sidebar-search-wrap") : null;
      if (wrap && !wrap.contains(ev.target)) {
        hideResults();
      }
    });
  })();

  // Draggable, persistent split bar between Knowledge Tree and main content
  (function initLayoutSplitter() {
    var splitter = document.getElementById("layout-splitter");
    if (!splitter) return;
    var STORAGE_KEY = "makulore.sidebarWidth";
    var DEFAULT_W = 300;
    var MIN_W = 200;

    function maxAllowedWidth() {
      return Math.max(240, Math.min(680, Math.floor((window.innerWidth || 1280) * 0.6)));
    }

    function clampWidth(w) {
      return Math.max(MIN_W, Math.min(maxAllowedWidth(), Math.round(w)));
    }

    function currentWidth() {
      var val = getComputedStyle(document.documentElement).getPropertyValue("--sidebar-w");
      var parsed = parseInt(val, 10);
      return isNaN(parsed) ? DEFAULT_W : parsed;
    }

    function applyWidth(w, persist) {
      var clamped = clampWidth(w);
      document.documentElement.style.setProperty("--sidebar-w", clamped + "px");
      splitter.setAttribute("aria-valuemin", String(MIN_W));
      splitter.setAttribute("aria-valuemax", String(maxAllowedWidth()));
      splitter.setAttribute("aria-valuenow", String(clamped));
      if (persist) {
        try {
          localStorage.setItem(STORAGE_KEY, String(clamped));
        } catch (_e) {}
      }
      return clamped;
    }

    applyWidth(currentWidth(), false);

    var dragging = false;

    splitter.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0 && ev.pointerType === "mouse") return;
      dragging = true;
      document.body.classList.add("is-resizing");
      splitter.classList.add("active");
      if (splitter.setPointerCapture) {
        splitter.setPointerCapture(ev.pointerId);
      }
      ev.preventDefault();
    });

    splitter.addEventListener("pointermove", function (ev) {
      if (!dragging) return;
      applyWidth(ev.clientX, false);
    });

    function stopDrag(ev) {
      if (!dragging) return;
      dragging = false;
      document.body.classList.remove("is-resizing");
      splitter.classList.remove("active");
      if (splitter.releasePointerCapture && ev && ev.pointerId !== undefined) {
        try {
          splitter.releasePointerCapture(ev.pointerId);
        } catch (_e) {}
      }
      applyWidth(currentWidth(), true);
    }

    splitter.addEventListener("pointerup", stopDrag);
    splitter.addEventListener("pointercancel", stopDrag);

    splitter.addEventListener("dblclick", function () {
      applyWidth(DEFAULT_W, true);
    });

    splitter.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        applyWidth(currentWidth() - 16, true);
      } else if (ev.key === "ArrowRight") {
        ev.preventDefault();
        applyWidth(currentWidth() + 16, true);
      } else if (ev.key === "Home") {
        ev.preventDefault();
        applyWidth(DEFAULT_W, true);
      }
    });

    window.addEventListener("resize", function () {
      applyWidth(currentWidth(), false);
    });
  })();

  // Drag-and-drop heading reordering and cross-parent/cross-level moving in Contents (TOC)
  (function initTocReorder() {
    var tocBox = document.querySelector(".toc-box[data-title-id]");
    if (!tocBox) return;
    var titleId = tocBox.getAttribute("data-title-id") || "";
    if (!titleId) return;

    var statusEl = tocBox.querySelector(".toc-status");
    var dragItem = null;
    var dropZone = "before";
    var isMoving = false;

    function setStatus(text, isError) {
      if (!statusEl) return;
      statusEl.textContent = text || "";
      statusEl.classList.toggle("is-error", Boolean(isError));
    }

    function clearIndicators() {
      tocBox.querySelectorAll(".toc-item").forEach(function (el) {
        el.classList.remove("drag-over-before", "drag-over-after", "drag-over-inside");
      });
    }

    function siblingItems(listEl) {
      var items = [];
      for (var i = 0; i < listEl.children.length; i++) {
        var child = listEl.children[i];
        if (child.classList && child.classList.contains("toc-item")) {
          items.push(child);
        }
      }
      return items;
    }

    tocBox.querySelectorAll('.toc-item[draggable="true"]').forEach(function (item) {
      item.addEventListener("dragstart", function (ev) {
        if (isMoving) {
          ev.preventDefault();
          return;
        }
        ev.stopPropagation();
        dragItem = item;
        item.classList.add("is-dragging");
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = "move";
          ev.dataTransfer.setData("text/plain", item.getAttribute("data-heading-id") || "");
        }
      });

      item.addEventListener("dragover", function (ev) {
        if (!dragItem || isMoving) return;
        if (item === dragItem || dragItem.contains(item)) return;
        ev.preventDefault();
        ev.stopPropagation();
        clearIndicators();

        var row = item.querySelector(":scope > .toc-row") || item;
        var rect = row.getBoundingClientRect();
        var relY = ev.clientY - rect.top;
        if (relY < rect.height * 0.28) {
          dropZone = "before";
          item.classList.add("drag-over-before");
        } else if (relY > rect.height * 0.72) {
          dropZone = "after";
          item.classList.add("drag-over-after");
        } else {
          dropZone = "inside";
          item.classList.add("drag-over-inside");
        }
        if (ev.dataTransfer) {
          ev.dataTransfer.dropEffect = "move";
        }
      });

      item.addEventListener("dragleave", function (ev) {
        if (ev.target === item || (item.contains(ev.target) && !item.contains(ev.relatedTarget))) {
          item.classList.remove("drag-over-before", "drag-over-after", "drag-over-inside");
        }
      });

      item.addEventListener("drop", function (ev) {
        if (!dragItem || isMoving) return;
        if (item === dragItem || dragItem.contains(item)) return;
        ev.preventDefault();
        ev.stopPropagation();
        clearIndicators();

        var dragId = dragItem.getAttribute("data-heading-id") || "";
        var srcList = dragItem.parentElement;
        var targetList = item.parentElement;
        var newParentId = null;
        var position = null;
        var beforeHeadingId = null;
        var afterHeadingId = null;

        if (dropZone === "inside") {
          newParentId = item.getAttribute("data-heading-id") || null;
          position = null;
          var existingChildList = item.querySelector(":scope > ul.toc-list");
          if (existingChildList && dragItem.parentElement === existingChildList) {
            var childSiblings = siblingItems(existingChildList);
            if (childSiblings.length && childSiblings[childSiblings.length - 1] === dragItem) {
              return;
            }
          }
        } else {
          newParentId = (targetList && targetList.getAttribute("data-parent-id")) || null;
          var targetAnchorId = item.getAttribute("data-heading-id") || "";
          var destWithoutDrag = siblingItems(targetList).filter(function (el) {
            return el !== dragItem;
          });
          var targetIdx = destWithoutDrag.indexOf(item);
          if (targetIdx === -1) return;
          position = dropZone === "before" ? targetIdx : targetIdx + 1;
          if (dropZone === "before") {
            beforeHeadingId = targetAnchorId || null;
          } else {
            afterHeadingId = targetAnchorId || null;
          }

          if (srcList === targetList) {
            var srcSiblings = siblingItems(srcList);
            if (position === srcSiblings.indexOf(dragItem)) {
              return;
            }
          }
        }

        isMoving = true;
        setStatus("Moving heading...", false);
        fetch("/api/v1/titles/" + encodeURIComponent(titleId) + "/headings/move", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            heading_id: dragId,
            new_parent_heading_id: newParentId,
            position: position,
            before_heading_id: beforeHeadingId,
            after_heading_id: afterHeadingId,
          }),
        })
          .then(function (res) {
            if (!res.ok) {
              return res
                .json()
                .catch(function () {
                  return {};
                })
                .then(function (data) {
                  var msg = "Failed to move heading";
                  if (data && Array.isArray(data.detail)) {
                    msg = data.detail.map(function (d) { return (d && d.msg) ? d.msg : String(d); }).join("; ");
                  } else if (data && data.detail) {
                    msg = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
                  }
                  throw new Error(msg);
                });
            }
            window.location.reload();
          })
          .catch(function (err) {
            isMoving = false;
            setStatus(err && err.message ? err.message : "Failed to move heading", true);
          });
      });

      item.addEventListener("dragend", function (ev) {
        ev.stopPropagation();
        item.classList.remove("is-dragging");
        clearIndicators();
        dragItem = null;
      });
    });
  })();

  // Curate Records: "Show active only" switch
  document.addEventListener("change", function (ev) {
    var toggle = ev.target;
    if (!toggle || !toggle.matches || !toggle.matches("input[data-active-only-toggle]")) return;
    var nextUrl = toggle.checked
      ? toggle.getAttribute("data-url-on")
      : toggle.getAttribute("data-url-off");
    if (nextUrl) {
      window.location.assign(nextUrl);
    }
  });

  // Curate Records form: lazy DOM hydration + inline searchable "Superseded by" combobox + Cancel reset
  var curateCatalogCache = null;
  function getCurateCatalog() {
    if (curateCatalogCache !== null) return curateCatalogCache;
    var el = document.getElementById("curate-catalog-data");
    if (!el) {
      curateCatalogCache = { titles: [], records: [] };
      return curateCatalogCache;
    }
    try {
      curateCatalogCache = JSON.parse(el.textContent || "{}") || { titles: [], records: [] };
    } catch (_e) {
      curateCatalogCache = { titles: [], records: [] };
    }
    return curateCatalogCache;
  }

  function hydrateTitleSelect(sel) {
    if (!sel || sel.getAttribute("data-hydrated") === "1") return;
    var catalog = getCurateCatalog();
    var titles = catalog.titles || [];
    var currentVal = sel.value || sel.getAttribute("data-lazy-titles") || "";
    var currentLabel = currentVal;
    if (sel.selectedOptions && sel.selectedOptions.length > 0) {
      currentLabel = sel.selectedOptions[0].textContent || currentVal;
    } else if (sel.options && sel.options.length > 0 && sel.selectedIndex >= 0) {
      currentLabel = sel.options[sel.selectedIndex].textContent || currentVal;
    }
    if (titles.length || currentVal) {
      while (sel.firstChild) {
        sel.removeChild(sel.firstChild);
      }
      var hasCurrent = false;
      titles.forEach(function (t) {
        var opt = document.createElement("option");
        opt.value = t.id;
        opt.textContent = t.full_path;
        if (t.id === currentVal) {
          opt.selected = true;
          opt.defaultSelected = true;
          hasCurrent = true;
        }
        sel.appendChild(opt);
      });
      if (currentVal && !hasCurrent) {
        var fallbackOpt = document.createElement("option");
        fallbackOpt.value = currentVal;
        fallbackOpt.textContent = currentLabel;
        fallbackOpt.selected = true;
        fallbackOpt.defaultSelected = true;
        sel.appendChild(fallbackOpt);
      }
      if (currentVal) {
        sel.value = currentVal;
      }
    }
    sel.setAttribute("data-hydrated", "1");
  }

  function hydrateSupersededCombobox(box) {
    if (!box || box.getAttribute("data-hydrated") === "1") return;
    var menu = box.querySelector("[data-superseded-menu]");
    if (!menu) return;
    var catalog = getCurateCatalog();
    var records = catalog.records || [];
    var selfUuid = box.getAttribute("data-record-uuid") || "";
    var currentVal = box.getAttribute("data-current-superseded") || "";
    var emptyEl = menu.querySelector("[data-superseded-empty]");
    records.forEach(function (cand) {
      if (cand.uuid === selfUuid) return;
      var label =
        cand.uuid.slice(0, 8) +
        " \u00b7 " +
        cand.heading_label +
        (cand.snippet ? " \u2014 " + cand.snippet : "");
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "superseded-option" + (cand.uuid === currentVal ? " is-selected" : "");
      btn.setAttribute("role", "option");
      btn.setAttribute("data-value", cand.uuid);
      btn.setAttribute("data-label", label);
      btn.textContent = label;
      if (emptyEl) {
        menu.insertBefore(btn, emptyEl);
      } else {
        menu.appendChild(btn);
      }
    });
    box.setAttribute("data-hydrated", "1");
  }

  function buildLinkChip(id, label, archived) {
    var chip = document.createElement("span");
    chip.className = "link-chip" + (archived ? " link-chip-archived" : "");
    chip.setAttribute("data-link-chip", id);
    chip.setAttribute("data-link-label", label);
    chip.setAttribute("data-link-archived", archived ? "1" : "0");

    var hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = "linked_title_ids";
    hidden.value = id;
    chip.appendChild(hidden);

    var text = document.createElement("span");
    text.textContent = label;
    chip.appendChild(text);

    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "link-chip-remove";
    btn.setAttribute("data-remove-link-chip", "");
    btn.title = "Remove link";
    btn.setAttribute("aria-label", "Remove link");
    btn.textContent = "\u00d7";
    chip.appendChild(btn);
    return chip;
  }

  function refreshLinkedTitlePicker(editor) {
    if (!editor) return;
    var picker = editor.querySelector("select[data-linked-title-picker]");
    var chipsWrap = editor.querySelector("[data-linked-chips]");
    if (!picker || !chipsWrap) return;

    var form = editor.closest("form[data-record-edit-form]");
    var ownerSelect = form ? form.querySelector("select[name='title_id']") : null;
    var ownerId =
      (ownerSelect && ownerSelect.value) ||
      editor.getAttribute("data-owner-title-id") ||
      "";

    var selectedIds = {};
    Array.prototype.slice
      .call(chipsWrap.querySelectorAll("[data-link-chip]"))
      .forEach(function (chip) {
        var cid = chip.getAttribute("data-link-chip") || "";
        if (cid && cid === ownerId) {
          chip.remove();
          return;
        }
        if (cid) selectedIds[cid] = true;
      });

    while (picker.firstChild) {
      picker.removeChild(picker.firstChild);
    }
    var placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "+ Add linked title...";
    picker.appendChild(placeholder);

    var titles = (getCurateCatalog().titles || []).filter(function (t) {
      return t.id && t.id !== ownerId && !selectedIds[t.id] && !t.archived;
    });
    titles.forEach(function (t) {
      var opt = document.createElement("option");
      opt.value = t.id;
      opt.textContent = t.full_path;
      picker.appendChild(opt);
    });
    picker.value = "";
  }

  function hydrateLinkedTitlesEditor(editor) {
    if (!editor) return;
    if (editor.getAttribute("data-hydrated") !== "1") {
      var chipsWrap = editor.querySelector("[data-linked-chips]");
      var initial = [];
      if (chipsWrap) {
        Array.prototype.slice
          .call(chipsWrap.querySelectorAll("[data-link-chip]"))
          .forEach(function (chip) {
            initial.push({
              id: chip.getAttribute("data-link-chip") || "",
              label: chip.getAttribute("data-link-label") || "",
              archived: chip.getAttribute("data-link-archived") === "1",
            });
          });
      }
      editor._initialLinks = initial;
      editor.setAttribute("data-hydrated", "1");
    }
    refreshLinkedTitlePicker(editor);
  }

  function hydrateRecordForm(form) {
    if (!form) return;
    var sel = form.querySelector("select[data-lazy-titles]");
    if (sel) hydrateTitleSelect(sel);
    var box = form.querySelector("[data-superseded-combobox]");
    if (box) hydrateSupersededCombobox(box);
    var linkEditor = form.querySelector("[data-linked-titles-editor]");
    if (linkEditor) hydrateLinkedTitlesEditor(linkEditor);
  }

  document.addEventListener(
    "toggle",
    function (ev) {
      var details = ev.target;
      if (!details || !details.open || !details.querySelector) return;
      var form = details.querySelector("form[data-record-edit-form]");
      if (form) hydrateRecordForm(form);
    },
    true
  );

  function getComboParts(el) {
    var box = el && el.closest ? el.closest("[data-superseded-combobox]") : null;
    if (!box) return null;
    hydrateSupersededCombobox(box);
    return {
      box: box,
      hidden: box.querySelector("[data-superseded-value]"),
      input: box.querySelector("[data-superseded-input]"),
      clearBtn: box.querySelector("[data-superseded-clear]"),
      menu: box.querySelector("[data-superseded-menu]"),
      emptyEl: box.querySelector("[data-superseded-empty]"),
      options: Array.prototype.slice.call(box.querySelectorAll(".superseded-option")),
    };
  }

  function getCommittedLabel(parts) {
    var val = parts.hidden ? parts.hidden.value : "";
    if (!val) return "";
    for (var i = 0; i < parts.options.length; i += 1) {
      if ((parts.options[i].getAttribute("data-value") || "") === val) {
        return parts.options[i].getAttribute("data-label") || "";
      }
    }
    return parts.input ? parts.input.getAttribute("data-initial-label") || "" : "";
  }

  function syncSelectedMarker(parts) {
    var currentVal = parts.hidden ? parts.hidden.value : "";
    parts.options.forEach(function (opt) {
      var isSel = (opt.getAttribute("data-value") || "") === currentVal;
      opt.classList.toggle("is-selected", isSel);
    });
    if (parts.clearBtn) {
      parts.clearBtn.hidden = !currentVal;
    }
  }

  function clearActiveOption(parts) {
    parts.options.forEach(function (opt) {
      opt.classList.remove("is-active");
    });
  }

  function visibleOptions(parts) {
    return parts.options.filter(function (opt) {
      return !opt.hidden;
    });
  }

  function setActiveOption(parts, targetOpt) {
    clearActiveOption(parts);
    if (!targetOpt) return;
    targetOpt.classList.add("is-active");
    if (typeof targetOpt.scrollIntoView === "function") {
      targetOpt.scrollIntoView({ block: "nearest" });
    }
  }

  function filterComboboxOptions(parts, rawNeedle) {
    var needle = (rawNeedle || "").trim().toLowerCase();
    var matches = 0;
    parts.options.forEach(function (opt) {
      var val = (opt.getAttribute("data-value") || "").toLowerCase();
      var label = (opt.getAttribute("data-label") || opt.textContent || "").toLowerCase();
      var show = !needle ? true : val !== "" && (label.indexOf(needle) !== -1 || val.indexOf(needle) !== -1);
      opt.hidden = !show;
      if (show) matches += 1;
    });
    if (parts.emptyEl) {
      parts.emptyEl.hidden = matches > 0;
    }
    var vis = visibleOptions(parts);
    if (needle && vis.length > 0) {
      setActiveOption(parts, vis[0]);
    } else {
      clearActiveOption(parts);
    }
  }

  function openCombobox(parts) {
    if (!parts.menu || !parts.input) return;
    document.querySelectorAll("[data-superseded-menu]").forEach(function (other) {
      if (other !== parts.menu) {
        other.hidden = true;
        var otherBox = other.closest("[data-superseded-combobox]");
        var otherInput = otherBox ? otherBox.querySelector("[data-superseded-input]") : null;
        if (otherInput) otherInput.setAttribute("aria-expanded", "false");
      }
    });
    filterComboboxOptions(parts, "");
    syncSelectedMarker(parts);
    parts.menu.hidden = false;
    parts.input.setAttribute("aria-expanded", "true");
    var selectedOpt = parts.options.filter(function (opt) {
      return opt.classList.contains("is-selected") && !opt.hidden;
    })[0];
    setActiveOption(parts, selectedOpt || null);
  }

  function closeCombobox(parts, restoreCommitted) {
    if (!parts.menu || !parts.input) return;
    parts.menu.hidden = true;
    parts.input.setAttribute("aria-expanded", "false");
    clearActiveOption(parts);
    if (restoreCommitted) {
      if (!(parts.input.value || "").trim()) {
        if (parts.hidden) parts.hidden.value = "";
        parts.input.value = "";
        syncSelectedMarker(parts);
      } else {
        parts.input.value = getCommittedLabel(parts);
      }
    }
  }

  function commitOption(parts, value, label) {
    if (parts.hidden) parts.hidden.value = value || "";
    if (parts.input) parts.input.value = label || "";
    syncSelectedMarker(parts);
  }

  document.addEventListener("change", function (ev) {
    var sel = ev.target;
    if (!sel || !sel.matches || !sel.matches("select[data-status-select]")) return;
    var form = sel.closest("form[data-record-edit-form]");
    if (!form) return;
    var wrap = form.querySelector("[data-superseded-wrap]");
    if (wrap) {
      wrap.hidden = sel.value !== "superseded";
    }
  });

  document.addEventListener("focusin", function (ev) {
    var target = ev.target;
    if (target && target.matches && target.matches("select[data-lazy-titles]")) {
      hydrateTitleSelect(target);
      return;
    }
    if (!target || !target.matches || !target.matches("input[data-superseded-input]")) return;
    var parts = getComboParts(target);
    if (!parts) return;
    openCombobox(parts);
    if (target.value) {
      target.select();
    }
  });

  document.addEventListener("click", function (ev) {
    var target = ev.target;
    var optBtn = target && target.closest ? target.closest(".superseded-option") : null;
    if (optBtn) {
      var optParts = getComboParts(optBtn);
      if (optParts) {
        commitOption(
          optParts,
          optBtn.getAttribute("data-value") || "",
          optBtn.getAttribute("data-label") || ""
        );
        closeCombobox(optParts, false);
      }
      return;
    }
    var clrBtn = target && target.closest ? target.closest("[data-superseded-clear]") : null;
    if (clrBtn) {
      var clrParts = getComboParts(clrBtn);
      if (clrParts) {
        commitOption(clrParts, "", "");
        if (clrParts.input) clrParts.input.focus();
        openCombobox(clrParts);
      }
      return;
    }
    if (target && target.matches && target.matches("input[data-superseded-input]")) {
      var parts = getComboParts(target);
      if (parts && parts.menu && parts.menu.hidden) {
        openCombobox(parts);
      }
      return;
    }
    document.querySelectorAll("[data-superseded-menu]:not([hidden])").forEach(function (menu) {
      var box = menu.closest ? menu.closest("[data-superseded-combobox]") : null;
      if (box && !box.contains(target)) {
        var openParts = getComboParts(box);
        if (openParts && openParts.menu && !openParts.menu.hidden) {
          closeCombobox(openParts, true);
        }
      }
    });
  });

  document.addEventListener("input", function (ev) {
    var input = ev.target;
    if (!input || !input.matches || !input.matches("input[data-superseded-input]")) return;
    var parts = getComboParts(input);
    if (!parts) return;
    if (parts.menu && parts.menu.hidden) {
      parts.menu.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }
    if (!(input.value || "").trim()) {
      commitOption(parts, "", "");
      filterComboboxOptions(parts, "");
      return;
    }
    filterComboboxOptions(parts, input.value);
  });

  document.addEventListener("mousedown", function (ev) {
    var optBtn = ev.target && ev.target.closest ? ev.target.closest(".superseded-option") : null;
    var clrBtn = ev.target && ev.target.closest ? ev.target.closest("[data-superseded-clear]") : null;
    if (optBtn || clrBtn) {
      ev.preventDefault();
    }
  });

  document.addEventListener("keydown", function (ev) {
    var input = ev.target;
    if (!input || !input.matches || !input.matches("input[data-superseded-input]")) return;
    var parts = getComboParts(input);
    if (!parts) return;
    var isOpen = parts.menu && !parts.menu.hidden;

    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      if (!isOpen) {
        openCombobox(parts);
        return;
      }
      var vis = visibleOptions(parts);
      if (vis.length === 0) return;
      var idx = -1;
      for (var i = 0; i < vis.length; i += 1) {
        if (vis[i].classList.contains("is-active")) {
          idx = i;
          break;
        }
      }
      var nextIdx =
        ev.key === "ArrowDown"
          ? (idx + 1) % vis.length
          : idx <= 0
            ? vis.length - 1
            : idx - 1;
      setActiveOption(parts, vis[nextIdx]);
      return;
    }

    if (ev.key === "Enter" && isOpen) {
      ev.preventDefault();
      var visOpts = visibleOptions(parts);
      var activeOpt =
        visOpts.filter(function (opt) {
          return opt.classList.contains("is-active");
        })[0] || visOpts[0];
      if (activeOpt) {
        commitOption(
          parts,
          activeOpt.getAttribute("data-value") || "",
          activeOpt.getAttribute("data-label") || ""
        );
        closeCombobox(parts, false);
      } else {
        closeCombobox(parts, true);
      }
      return;
    }

    if (ev.key === "Escape" && isOpen) {
      ev.preventDefault();
      ev.stopPropagation();
      closeCombobox(parts, true);
    }
  });

  document.addEventListener("focusout", function (ev) {
    var box = ev.target && ev.target.closest ? ev.target.closest("[data-superseded-combobox]") : null;
    if (!box || box.getAttribute("data-hydrated") !== "1") return;
    var menu = box.querySelector("[data-superseded-menu]");
    if (!menu || menu.hidden) return;
    var nextFocus = ev.relatedTarget;
    if (nextFocus && box.contains(nextFocus)) return;
    var parts = getComboParts(box);
    if (!parts) return;
    setTimeout(function () {
      if (!parts.box.contains(document.activeElement)) {
        closeCombobox(parts, true);
      }
    }, 0);
  });

  document.addEventListener("reset", function (ev) {
    var form = ev.target;
    if (!form || !form.matches || !form.matches("form[data-record-edit-form]")) return;
    var parts = getComboParts(form.querySelector("[data-superseded-combobox]"));
    setTimeout(function () {
      var sel = form.querySelector("select[data-status-select]");
      var wrap = form.querySelector("[data-superseded-wrap]");
      if (sel && wrap) {
        wrap.hidden = sel.value !== "superseded";
      }
      if (parts && parts.hidden && parts.input) {
        var initVal = parts.hidden.getAttribute("data-initial-value") || "";
        var initLabel = parts.input.getAttribute("data-initial-label") || "";
        commitOption(parts, initVal, initLabel);
        closeCombobox(parts, false);
      }
      var linkEditor = form.querySelector("[data-linked-titles-editor]");
      if (linkEditor && Array.isArray(linkEditor._initialLinks)) {
        var chipsWrap = linkEditor.querySelector("[data-linked-chips]");
        if (chipsWrap) {
          while (chipsWrap.firstChild) {
            chipsWrap.removeChild(chipsWrap.firstChild);
          }
          linkEditor._initialLinks.forEach(function (item) {
            if (item.id) {
              chipsWrap.appendChild(buildLinkChip(item.id, item.label, item.archived));
            }
          });
        }
        refreshLinkedTitlePicker(linkEditor);
      }
      var details = form.closest("details");
      if (details) {
        details.open = false;
      }
    }, 0);
  });

  // Linked Titles editor: add chip on select, remove chip on x, refresh on owner title change
  document.addEventListener("change", function (ev) {
    var target = ev.target;
    if (!target || !target.matches) return;
    if (target.matches("select[data-linked-title-picker]")) {
      var val = target.value;
      if (!val) return;
      var editor = target.closest("[data-linked-titles-editor]");
      var chipsWrap = editor ? editor.querySelector("[data-linked-chips]") : null;
      if (!editor || !chipsWrap) return;
      var label =
        target.selectedOptions && target.selectedOptions[0]
          ? target.selectedOptions[0].textContent || val
          : val;
      chipsWrap.appendChild(buildLinkChip(val, label, false));
      refreshLinkedTitlePicker(editor);
      return;
    }
    if (target.matches("select[data-lazy-titles]")) {
      var form = target.closest("form[data-record-edit-form]");
      var linkEd = form ? form.querySelector("[data-linked-titles-editor]") : null;
      if (linkEd) refreshLinkedTitlePicker(linkEd);
    }
  });

  document.addEventListener("click", function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest("[data-remove-link-chip]") : null;
    if (!btn) return;
    var chip = btn.closest("[data-link-chip]");
    var editor = btn.closest("[data-linked-titles-editor]");
    if (chip) chip.remove();
    if (editor) refreshLinkedTitlePicker(editor);
  });

  // Title History tab: live filter across curation events
  document.addEventListener("input", function (ev) {
    var filterInput = ev.target;
    if (!filterInput || !filterInput.matches || !filterInput.matches("input[data-history-filter]")) {
      return;
    }
    var card = filterInput.closest(".card") || document;
    var items = card.querySelectorAll("[data-history-item]");
    var needle = (filterInput.value || "").trim().toLowerCase();
    var visible = 0;
    items.forEach(function (item) {
      var hay = (
        (item.textContent || "") +
        " " +
        (item.getAttribute("data-entity-id") || "")
      ).toLowerCase();
      var match = !needle || hay.indexOf(needle) !== -1;
      item.hidden = !match;
      if (match) visible += 1;
    });
    var emptyEl = card.querySelector("[data-history-empty]");
    if (emptyEl) {
      emptyEl.hidden = visible > 0 || items.length === 0;
    }
  });
})();
