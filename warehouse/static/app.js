(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) return meta.content;
    var input = document.querySelector('input[name="csrf"]');
    return input ? input.value : "";
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function renderResult(box, data) {
    box.hidden = false;
    box.textContent = "";
    box.className = "result " + (data.ok ? "ok" : "bad");

    if (data.ok) {
      box.appendChild(el("h3", null, "整批入账成功，归入 " + data.target_month));
      var s = data.summary || {};
      box.appendChild(
        el(
          "p",
          null,
          "共 " + s.rows + " 行：新增 " + s.new + "，更正 " + s.corrected +
            "，沿用当前值 " + s.noop + "。"
        )
      );
      var p = el("p", "muted", "底表已刷新。");
      box.appendChild(p);
      window.setTimeout(function () {
        window.location.href =
          "/?month=" + encodeURIComponent(data.pending_month);
      }, 900);
      return;
    }

    box.appendChild(el("h3", null, data.error || "批次未通过校验"));
    var details = data.details || [];
    if (details.length) {
      var list = el("ul");
      details.forEach(function (item) {
        var text = "第 " + item.line + " 行";
        if (item.ticket_no) text += "（" + item.ticket_no + "）";
        text += "：" + item.message;
        list.appendChild(el("li", null, text));
      });
      box.appendChild(list);
    }
    if (data.details_truncated) {
      box.appendChild(
        el("p", "muted", "仅显示前 " + details.length + " 条，共 " + data.detail_count + " 条。")
      );
    }
    box.appendChild(el("p", "muted", "整批退回，未写入任何数据，原单据与底表保持不变。"));
  }

  var form = document.getElementById("upload-form");
  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var box = document.getElementById("upload-result");
      var button = form.querySelector('button[type="submit"]');
      var fileInput = form.querySelector('input[type="file"]');
      if (!fileInput.files.length) {
        renderResult(box, { ok: false, error: "请选择要上传的 CSV 文件" });
        return;
      }
      var body = new FormData();
      body.append("file", fileInput.files[0]);
      body.append("target_month", form.target_month.value);

      button.disabled = true;
      button.textContent = "校验中…";

      fetch("/api/upload", {
        method: "POST",
        body: body,
        headers: { "X-CSRF-Token": csrfToken(), "Accept": "application/json" },
      })
        .then(function (response) {
          return response.json().then(function (data) {
            if (!response.ok) {
              data.ok = false;
              if (!data.error) data.error = "上传失败（HTTP " + response.status + "）";
            }
            return data;
          });
        })
        .catch(function () {
          return { ok: false, error: "网络中断，未确认本次上传是否生效，请刷新后核对底表" };
        })
        .then(function (data) {
          button.disabled = false;
          button.textContent = "上传并校验整批";
          renderResult(box, data);
          if (data.ok) {
            fileInput.value = "";
          }
        });
    });
  }

  document.querySelectorAll("[data-seal]").forEach(function (button) {
    button.addEventListener("click", function () {
      var month = button.getAttribute("data-seal");
      if (!window.confirm("封存 " + month + " 后底表将不可更改，并自动进入下一个月。确认封存？")) {
        return;
      }
      var form = document.createElement("form");
      form.method = "post";
      form.action = "/seal";
      [["csrf", csrfToken()], ["month", month]].forEach(function (pair) {
        var input = document.createElement("input");
        input.type = "hidden";
        input.name = pair[0];
        input.value = pair[1];
        form.appendChild(input);
      });
      document.body.appendChild(form);
      form.submit();
    });
  });

  // ------------------------------------------------------------- split

  function renderSplitConflictList(box, items) {
    if (!items || !items.length) return;
    var list = el("ul");
    items.forEach(function (item) {
      var text = item.line ? "第 " + item.line + " 行" : "拆单";
      if (item.ticket_no) text += "（" + item.ticket_no + "）";
      text += "：" + item.message;
      list.appendChild(el("li", null, text));
    });
    box.appendChild(list);
  }

  function renderPreview(box, data) {
    box.hidden = false;
    box.textContent = "";
    box.className = "result " + (data.conflicts && data.conflicts.length ? "bad" : "ok");
    var combined = data.combined || {};
    box.appendChild(
      el(
        "h3",
        null,
        "合称单 " + combined.ticket_no + " · 修订号 " + combined.current_revision
      )
    );
    box.appendChild(
      el(
        "p",
        null,
        "清运月 " + combined.collection_month + " · " + combined.street + " · " +
          combined.weight_grams / 1000 + " kg"
      )
    );
    if (data.rows && data.rows.length) {
      var table = el("table", "ledger compact");
      var head = el("tr");
      ["分票单号", "清运月", "街道", "净重(kg)", "修订号"].forEach(function (label) {
        head.appendChild(el("th", null, label));
      });
      table.appendChild(head);
      var sum = 0;
      data.rows.forEach(function (row) {
        sum += row.grams;
        var tr = el("tr");
        tr.appendChild(el("td", null, row.ticket_no));
        tr.appendChild(el("td", null, row.collection_month));
        tr.appendChild(el("td", null, row.street));
        tr.appendChild(el("td", "num", row.grams / 1000));
        tr.appendChild(el("td", "num", row.revision));
        table.appendChild(tr);
      });
      var totalRow = el("tr");
      totalRow.appendChild(el("th", null, "合计"));
      totalRow.appendChild(el("td", null, ""));
      totalRow.appendChild(el("td", null, ""));
      totalRow.appendChild(el("td", "num", sum / 1000));
      totalRow.appendChild(el("td", null, ""));
      table.appendChild(totalRow);
      box.appendChild(table);
    }
    if (data.conflicts && data.conflicts.length) {
      box.appendChild(el("p", null, "核对未通过，确认时整次退回："));
      renderSplitConflictList(box, data.conflicts);
    } else {
      box.appendChild(el("p", "muted", "核对通过，可以确认拆单。"));
    }
  }

  function renderSplitSuccess(box, data) {
    box.hidden = false;
    box.textContent = "";
    box.className = "result ok";
    var split = data.split || {};
    box.appendChild(el("h3", null, "拆单已生效，入账月份 " + data.target_month));
    var s = data.summary || {};
    box.appendChild(
      el(
        "p",
        null,
        "合称单 " + s.reversed_ticket + " 已冲回；新分票 " + s.new +
          " 张入账，沿用已入账分票 " + s.kept + " 张。"
      )
    );
    box.appendChild(el("p", "muted", "拆单记录、单据与底表已在同一事务内写入。"));
    var link = el("a", "btn primary", "查看 " + data.pending_month + " 底表");
    link.href = "/?month=" + encodeURIComponent(data.pending_month);
    box.appendChild(link);
  }

  function renderCombinedOnly(box, data) {
    box.hidden = false;
    box.textContent = "";
    box.className = "result ok";
    var combined = data.combined || {};
    box.appendChild(el("h3", null, "合称单 " + combined.ticket_no));
    box.appendChild(
      el(
        "p",
        null,
        "当前修订号：修订号 " + combined.current_revision
      )
    );
    box.appendChild(
      el(
        "p",
        null,
        "清运月 " + combined.collection_month + " · " + combined.street + " · " +
          combined.weight_grams / 1000 + " kg"
      )
    );
    var hint = el("p", "muted", "请把当前修订号 " + combined.current_revision +
      " 填入“核对时的修订号”，再附分票 CSV 核对。");
    box.appendChild(hint);
  }

  var splitForm = document.getElementById("split-form");
  if (splitForm) {
    splitForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var action = event.submitter
        ? event.submitter.getAttribute("data-split-action")
        : "preview";
      var box = document.getElementById("split-result");
      var fileInput = splitForm.querySelector('input[type="file"]');
      if (!splitForm.combined_ticket_no.value.trim()) {
        renderResult(box, { ok: false, error: "请填写合称单号" });
        return;
      }
      if (action !== "check" && !splitForm.expected_revision.value.trim()) {
        renderResult(box, { ok: false, error: "请填写核对时的修订号" });
        return;
      }
      if (action !== "check" && !fileInput.files.length) {
        renderResult(box, { ok: false, error: "请选择分票 CSV 文件" });
        return;
      }
      if (
        action === "confirm" &&
        !window.confirm("确认后将冲回合称单并在当前待封月补记分票，确定生效？")
      ) {
        return;
      }

      var body = new FormData();
      body.append("combined_ticket_no", splitForm.combined_ticket_no.value.trim());
      if (splitForm.expected_revision.value.trim()) {
        body.append("expected_revision", splitForm.expected_revision.value.trim());
      }
      if (fileInput.files.length) body.append("file", fileInput.files[0]);

      var buttons = splitForm.querySelectorAll('button[type="submit"]');
      buttons.forEach(function (button) {
        button.disabled = true;
      });
      var endpoint = action === "confirm" ? "/api/split/confirm" : "/api/split/preview";

      fetch(endpoint, {
        method: "POST",
        body: body,
        headers: { "X-CSRF-Token": csrfToken(), "Accept": "application/json" },
      })
        .then(function (response) {
          return response.json().then(function (data) {
            if (!response.ok) {
              data.ok = false;
              if (!data.error) data.error = "拆单失败（HTTP " + response.status + "）";
            }
            return data;
          });
        })
        .catch(function () {
          return { ok: false, error: "网络中断，未确认本次拆单是否生效，请刷新后核对底表" };
        })
        .then(function (data) {
          buttons.forEach(function (button) {
            button.disabled = false;
          });
          if (!data.ok) {
            renderResult(box, data);
            return;
          }
          if (action === "confirm") renderSplitSuccess(box, data);
          else if (action === "check") renderCombinedOnly(box, data);
          else renderPreview(box, data);
        });
    });
  }

  var lookupForm = document.getElementById("lookup-form");
  if (lookupForm) {
    lookupForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var box = document.getElementById("lookup-result");
      var ticketNo = lookupForm.ticket_no.value.trim();
      if (!ticketNo) return;
      box.hidden = false;
      box.className = "result";
      box.textContent = "查询中…";
      fetch("/api/split/lookup?ticket_no=" + encodeURIComponent(ticketNo), {
        headers: { "Accept": "application/json" },
      })
        .then(function (response) {
          return response.json();
        })
        .then(function (data) {
          box.textContent = "";
          if (!data.ok) {
            box.className = "result bad";
            box.appendChild(el("h3", null, data.error || "查询失败"));
            renderSplitConflictList(box, data.details);
            return;
          }
          if (!data.found) {
            box.className = "result bad";
            box.appendChild(el("h3", null, "未找到拆单记录"));
            box.appendChild(
              el("p", "muted", "单号 " + data.ticket_no + " 没有参加过拆单。")
            );
            return;
          }
          var split = data.split;
          box.className = "result ok";
          box.appendChild(el("h3", null, "拆单记录"));
          box.appendChild(
            el("p", null, "合称单 " + split.combined_ticket_no + "（修订号 " +
              split.combined_revision + "）")
          );
          box.appendChild(el("p", null, "拆单入账月：" + split.split_month));
          var list = el("ul");
          split.tickets.forEach(function (item) {
            var text = item.ticket_no + " · " + item.street + " · " +
              item.weight_grams / 1000 + " kg · 修订号 " + item.revision;
            if (item.already_booked) text += "（原分录保留）";
            list.appendChild(el("li", null, text));
          });
          box.appendChild(list);
        })
        .catch(function () {
          box.className = "result bad";
          box.textContent = "查询失败，请稍后重试。";
        });
    });
  }
})();
