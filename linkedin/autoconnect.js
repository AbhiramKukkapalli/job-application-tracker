/**
 * LinkedIn Auto-Connect Script
 * ============================
 * Paste this into your browser DevTools console while on a LinkedIn
 * People Search results page (e.g. searching for recruiters at a company).
 *
 * Usage:
 *   1. Go to: https://www.linkedin.com/search/results/people/
 *              ?keywords=<Company>+recruiter+engineering&network=["F","S"]
 *   2. Open DevTools → Console (F12)
 *   3. Paste the entire script and press Enter
 *
 * ⚠️  LinkedIn limits: ~100 invites/week on free accounts.
 *     Keep maxRequests ≤ 20 per search session to stay safe.
 */

var Linkedin = {
  config: {
    scrollDelay: 3000,
    actionDelay: 5000,
    nextPageDelay: 5000,
    // set to -1 for no limit (use 10-20 per session to stay safe)
    maxRequests: 15,
    totalRequestsSent: 0,
    // set to false to skip adding note in invites
    addNote: true,
    // {{name}} is replaced with the recipient's first name
    note: "Hi {{name}}, I recently applied for the __ROLE__ position at __COMPANY__ and would love to connect. I have a strong background in SRE, DevOps, and cloud infrastructure. Looking forward to connecting!",
  },

  init: function (data, config) {
    console.info("INFO: script initialized on the page...");
    console.debug("DEBUG: scrolling to bottom in " + config.scrollDelay + " ms");
    setTimeout(() => this.scrollBottom(data, config), config.actionDelay);
  },

  scrollBottom: function (data, config) {
    window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" });
    console.debug("DEBUG: scrolling to top in " + config.scrollDelay + " ms");
    setTimeout(() => this.scrollTop(data, config), config.scrollDelay);
  },

  scrollTop: function (data, config) {
    window.scrollTo({ top: 0, behavior: "smooth" });
    console.debug("DEBUG: inspecting elements in " + config.scrollDelay + " ms");
    setTimeout(() => this.inspect(data, config), config.scrollDelay);
  },

  inspect: function (data, config) {
    var totalRows = this.totalRows();
    console.debug("DEBUG: total search results found on page are " + totalRows);
    if (totalRows >= 0) {
      this.compile(data, config);
    } else {
      console.warn("WARN: end of search results!");
      this.complete(config);
    }
  },

  compile: function (data, config) {
    var elements = document.querySelectorAll("button");
    data.pageButtons = [...elements].filter(function (element) {
      return element.textContent.trim() === "Connect";
    });
    if (!data.pageButtons || data.pageButtons.length === 0) {
      console.warn("ERROR: no connect buttons found on page!");
      console.info("INFO: moving to next page...");
      setTimeout(() => { this.nextPage(config); }, config.nextPageDelay);
    } else {
      data.pageButtonTotal = data.pageButtons.length;
      console.info("INFO: " + data.pageButtonTotal + " connect buttons found");
      data.pageButtonIndex = 0;
      var names = document.getElementsByClassName("entity-result__title-line");
      names = [...names].filter(function (element) {
        return element.parentNode.parentNode.parentNode.parentNode
          .parentNode.parentNode.parentNode.parentNode
          .textContent.includes("Connect\n");
      });
      data.connectNames = [...names].map(function (element) {
        return element.innerText.split(" ")[0];
      });
      console.debug("DEBUG: starting to send invites in " + config.actionDelay + " ms");
      setTimeout(() => { this.sendInvites(data, config); }, config.actionDelay);
    }
  },

  sendInvites: function (data, config) {
    console.debug("remaining requests " + config.maxRequests);
    if (config.maxRequests == 0) {
      console.info("INFO: max requests reached for the script run!");
      this.complete(config);
    } else {
      console.debug(
        "DEBUG: sending invite to " + (data.pageButtonIndex + 1) +
        " out of " + data.pageButtonTotal
      );
      var button = data.pageButtons[data.pageButtonIndex];
      button.click();
      if (config.addNote && config.note) {
        setTimeout(() => this.clickAddNote(data, config), config.actionDelay);
      } else {
        setTimeout(() => this.clickDone(data, config), config.actionDelay);
      }
    }
  },

  clickAddNote: function (data, config) {
    var buttons = document.querySelectorAll("button");
    var addNoteButton = Array.prototype.filter.call(buttons, function (el) {
      return el.textContent.trim() === "Add a note";
    });
    if (addNoteButton && addNoteButton[0]) {
      addNoteButton[0].click();
      setTimeout(() => this.pasteNote(data, config), config.actionDelay);
    } else {
      setTimeout(() => this.clickDone(data, config), config.actionDelay);
    }
  },

  pasteNote: function (data, config) {
    var noteTextBox = document.getElementById("custom-message");
    noteTextBox.value = config.note.replace(
      "{{name}}",
      data.connectNames[data.pageButtonIndex]
    );
    noteTextBox.dispatchEvent(new Event("input", { bubbles: true }));
    setTimeout(() => this.clickDone(data, config), config.actionDelay);
  },

  clickDone: function (data, config) {
    var buttons = document.querySelectorAll("button");
    var doneButton = Array.prototype.filter.call(buttons, function (el) {
      return el.textContent.trim() === "Send";
    });
    if (doneButton && doneButton[0]) {
      doneButton[0].click();
    }
    setTimeout(() => this.clickClose(data, config), config.actionDelay);
  },

  clickClose: function (data, config) {
    var closeButton = document.getElementsByClassName(
      "artdeco-modal__dismiss artdeco-button artdeco-button--circle artdeco-button--muted artdeco-button--2 artdeco-button--tertiary ember-view"
    );
    if (closeButton && closeButton[0]) {
      closeButton[0].click();
    }
    console.info(
      "INFO: invite sent to " + (data.pageButtonIndex + 1) +
      " out of " + data.pageButtonTotal
    );
    config.maxRequests--;
    config.totalRequestsSent++;
    if (data.pageButtonIndex === data.pageButtonTotal - 1) {
      setTimeout(() => this.nextPage(config), config.actionDelay);
    } else {
      data.pageButtonIndex++;
      setTimeout(() => this.sendInvites(data, config), config.actionDelay);
    }
  },

  nextPage: function (config) {
    var pagerButton = document.getElementsByClassName(
      "artdeco-pagination__button--next"
    );
    if (
      !pagerButton ||
      pagerButton.length === 0 ||
      pagerButton[0].hasAttribute("disabled")
    ) {
      console.info("INFO: no next page button found!");
      return this.complete(config);
    }
    console.info("INFO: Going to next page...");
    pagerButton[0].click();
    setTimeout(() => this.init({}, config), config.nextPageDelay);
  },

  complete: function (config) {
    console.info(
      "INFO: script completed after sending " +
      config.totalRequestsSent + " connection requests"
    );
  },

  totalRows: function () {
    var search_results = document.getElementsByClassName("search-result");
    return (search_results && search_results.length != 0)
      ? search_results.length : 0;
  },
};

Linkedin.init({}, Linkedin.config);
