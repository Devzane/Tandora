/* Tandora Outreach & Draft UI Interactive Enhancements (CSP-safe external script) */
(function () {
  "use strict";

  function syncFollowupControls() {
    var draftTypeSelect = document.querySelector("[data-draft-type-select]");
    var followupGroup = document.querySelector("[data-followup-group]");
    var followupSelect = document.querySelector("[data-followup-select]");

    if (!draftTypeSelect || !followupGroup || !followupSelect) {
      return;
    }

    function updateFollowupVisibility() {
      var isFollowup = draftTypeSelect.value === "followup";
      if (isFollowup) {
        followupGroup.classList.remove("is-hidden");
        followupSelect.disabled = false;
        if (!followupSelect.value) {
          followupSelect.value = "1";
        }
      } else {
        followupGroup.classList.add("is-hidden");
        followupSelect.value = "";
        followupSelect.disabled = true;
      }
    }

    updateFollowupVisibility();
    draftTypeSelect.addEventListener("change", updateFollowupVisibility);
  }

  function wireLoadingForms() {
    var forms = document.querySelectorAll("[data-outreach-form]");
    forms.forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (form.getAttribute("data-submitting") === "true") {
          event.preventDefault();
          return;
        }
        form.setAttribute("data-submitting", "true");
        form.classList.add("is-submitting");

        var buttons = form.querySelectorAll('button[type="submit"]');
        buttons.forEach(function (btn) {
          var loadingLabel = btn.getAttribute("data-loading-label");
          if (loadingLabel) {
            btn.setAttribute("data-original-label", btn.textContent || "");
            btn.textContent = loadingLabel;
          }
          btn.disabled = true;
        });

        var indicator = form.querySelector("[data-loading-indicator]");
        if (indicator) {
          indicator.classList.add("is-visible");
        }
      });
    });
  }

  function normalizeText(value) {
    return (value || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
  }

  function countParagraphs(text) {
    if (!text) {
      return 0;
    }
    var parts = text.split(/\n\s*\n/).filter(function (part) {
      return part.trim().length > 0;
    });
    return parts.length;
  }

  function wireDraftEditorMetrics() {
    var editorForm = document.querySelector("[data-draft-edit-form]");
    if (!editorForm) {
      return;
    }

    var subjectInput = editorForm.querySelector("[data-draft-subject]");
    var bodyInput = editorForm.querySelector("[data-draft-body]");
    var subjectCountEl = document.getElementById("draft-subject-count");
    var bodyCountEl = document.getElementById("draft-body-count");
    var paragraphCountEl = document.getElementById("draft-paragraph-count");
    var changeStateEl = document.getElementById("draft-change-state");

    if (!subjectInput || !bodyInput) {
      return;
    }

    var initialSubject = normalizeText(editorForm.getAttribute("data-initial-subject"));
    var initialBody = normalizeText(editorForm.getAttribute("data-initial-body"));

    function updateMetrics() {
      var cleanSubject = subjectInput.value.trim();
      var cleanBody = normalizeText(bodyInput.value);
      var paragraphCount = countParagraphs(cleanBody);

      if (subjectCountEl) {
        subjectCountEl.textContent = cleanSubject.length + " / 150 chars";
        subjectCountEl.classList.toggle(
          "metric-ok",
          cleanSubject.length >= 5 && cleanSubject.length <= 150
        );
        subjectCountEl.classList.toggle(
          "metric-warn",
          cleanSubject.length < 5 || cleanSubject.length > 150
        );
      }

      if (bodyCountEl) {
        bodyCountEl.textContent = cleanBody.length + " / 2500 chars";
        bodyCountEl.classList.toggle(
          "metric-ok",
          cleanBody.length >= 50 && cleanBody.length <= 2500
        );
        bodyCountEl.classList.toggle(
          "metric-warn",
          cleanBody.length < 50 || cleanBody.length > 2500
        );
      }

      if (paragraphCountEl) {
        paragraphCountEl.textContent = paragraphCount + " / 3 paragraphs";
        paragraphCountEl.classList.toggle("metric-ok", paragraphCount === 3);
        paragraphCountEl.classList.toggle("metric-warn", paragraphCount !== 3);
      }

      if (changeStateEl) {
        var changed = cleanSubject !== initialSubject || cleanBody !== initialBody;
        changeStateEl.textContent = changed
          ? "Modified - ready to save as a new immutable version"
          : "Unchanged from source version (edits must differ to save)";
        changeStateEl.classList.toggle("metric-ok", changed);
        changeStateEl.classList.toggle("metric-warn", !changed);
      }
    }

    updateMetrics();
    subjectInput.addEventListener("input", updateMetrics);
    bodyInput.addEventListener("input", updateMetrics);
  }

  document.addEventListener("DOMContentLoaded", function () {
    syncFollowupControls();
    wireLoadingForms();
    wireDraftEditorMetrics();
  });
})();
