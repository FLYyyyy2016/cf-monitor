import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "io.github.flyyyyy2016.cf-monitor"

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  // Public/inspectable state (avoid Item property names like state/visible/enabled)
  property bool popupOpen: false
  property int activeTab: 0          // 0: Overview, 1: IP Pool, 2: History
  property string topMode: "ai"      // "ai" | "web"
  property string trendMode: "active" // "active" | "all"
  property string poolFilter: "all"  // "all" | "ai" | "web" | "active" | "warm" | "cooldown" | "marked"
  property string historyMode: "releases" // "releases" | "events"
  property string searchText: ""
  property string selectedIp: ""
  property int selectedReleaseId: -1

  property bool loaded: false
  property bool loadOk: false
  property string loadError: ""
  property bool busyRefresh: false
  property bool busyMark: false
  property string toastText: ""
  property bool toastIsError: false

  property var snapshot: ({})
  property var serviceInfo: ({})
  property var summaryInfo: ({})
  property var trendList: []
  property var failureList: []
  property var topAiList: []
  property var topWebList: []
  property var ipList: []
  property var releaseList: []
  property var eventList: []

  // Derived counters for bar button
  readonly property bool monitorRunning: serviceInfo && serviceInfo.active === true
  readonly property int aiOkCount: summaryInfo && summaryInfo.ai_ok !== undefined ? Number(summaryInfo.ai_ok) : 0
  readonly property int webOkCount: summaryInfo && summaryInfo.web_ok !== undefined ? Number(summaryInfo.web_ok) : 0
  readonly property int activeCount: summaryInfo && summaryInfo.tiers ? Number(summaryInfo.tiers.active || 0) : 0
  readonly property int warmCount: summaryInfo && summaryInfo.tiers ? Number(summaryInfo.tiers.warm || 0) : 0
  readonly property int coldCount: summaryInfo && summaryInfo.tiers ? Number(summaryInfo.tiers.cold || 0) : 0
  readonly property int cooldownCount: summaryInfo && summaryInfo.tiers ? Number(summaryInfo.tiers.cooldown || 0) : 0
  readonly property bool isAlert: loaded && (!loadOk || !monitorRunning || aiOkCount < 5)

  readonly property string barLabel: loaded && loadOk
    ? "\u{F0160} " + aiOkCount + "/" + webOkCount
    : (loaded ? "\u{F015F} !" : "\u{F015F} --")

  // Resolved helper path inside plugin folder (no shell interpolation ever)
  readonly property string helperPath: String(Qt.resolvedUrl("cf_status.py")).replace(/^file:\/\//, "")

  // Filtered IP pool list for Tab 1
  readonly property var filteredIps: {
    var q = String(searchText || "").trim().toLowerCase()
    var f = poolFilter
    var src = ipList || []
    var out = []
    for (var i = 0; i < src.length; i++) {
      var item = src[i]
      if (!item) continue
      if (f === "live" && !item.in_release) continue
      if (f === "ai" && !item.ai_ok) continue
      if (f === "web" && !item.web_ok) continue
      if (f === "active" && item.tier !== "active") continue
      if (f === "warm" && item.tier !== "warm") continue
      if (f === "cooldown" && item.tier !== "cooldown") continue
      if (f === "marked" && !item.manual_tag) continue
      if (q.length > 0) {
        var hay = (
          String(item.ip || "") + " " +
          String(item.node_label || "") + " " +
          String(item.colo || "") + " " +
          String(item.cc || "") + " " +
          String(item.tier || "") + " " +
          String(item.gem_status || "") + " " +
          String(item.yt_status || "") + " " +
          String(item.manual_tag || "")
        ).toLowerCase()
        if (hay.indexOf(q) === -1) continue
      }
      out.push(item)
    }
    return out
  }

  readonly property int maxFailureCount: {
    var m = 1
    var arr = failureList || []
    for (var i = 0; i < arr.length; i++) {
      var c = Number(arr[i].count || 0)
      if (c > m) m = c
    }
    return m
  }

  // Palette helpers (theme-aware)
  readonly property color bgSurface: Util.alpha(Commons.Color.popups.text, 0.05)
  readonly property color bgSurfaceHover: Util.alpha(Commons.Color.popups.text, 0.10)
  readonly property color bgSurfaceStrong: Util.alpha(Commons.Color.popups.text, 0.14)
  readonly property color borderSubtle: Util.alpha(Commons.Color.popups.text, 0.12)
  readonly property color textMuted: Util.alpha(Commons.Color.popups.text, 0.62)
  readonly property color colorGood: "#6fbf73"
  readonly property color colorWarn: Commons.Color.warning
  readonly property color colorBad: Commons.Color.urgent
  readonly property color colorAccent: Commons.Color.accent

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  // Neutralize markup before passing dynamic text to Omarchy-owned tooltip sink
  function plainTooltip(value) {
    return String(value || "")
      .replace(/[\u0000-\u001f\u007f]/g, " ")
      .replace(/&/g, "＆")
      .replace(/</g, "‹")
      .replace(/>/g, "›")
      .slice(0, 260)
  }

  function close() {
    popupOpen = false
  }

  function showToast(msg, isErr) {
    toastText = String(msg || "").slice(0, 80)
    toastIsError = !!isErr
    toastTimer.restart()
  }

  function formatAge(seconds) {
    if (seconds === null || seconds === undefined || isNaN(seconds)) return "--"
    var s = Math.max(0, Math.round(Number(seconds)))
    if (s < 60) return strings.t("status.ago_s").arg(String(s))
    if (s < 3600) return strings.t("status.ago_m").arg(String(Math.floor(s / 60)))
    return strings.t("status.ago_h").arg(String(Math.floor(s / 3600)))
  }

  function pctText(val) {
    if (val === null || val === undefined || isNaN(val)) return "--"
    return String(Math.round(Number(val))) + "%"
  }

  function tierColor(tier) {
    if (tier === "active") return root.colorGood
    if (tier === "warm") return root.colorWarn
    if (tier === "cooldown") return root.colorBad
    return root.textMuted
  }

  function tagLabel(tag) {
    if (tag === "pinned") return strings.t("action.pin")
    if (tag === "good") return strings.t("action.good")
    if (tag === "bad_gemini") return "Gem!"
    if (tag === "bad_antigravity") return "AG!"
    if (tag === "bad_dead") return strings.t("action.bad_dead")
    return tag
  }

  function availColor(rate) {
    if (rate === null || rate === undefined) return root.textMuted
    var n = Number(rate)
    if (n >= 90) return root.colorGood
    if (n >= 70) return root.colorWarn
    return root.colorBad
  }

  function applySnapshot(raw) {
    busyRefresh = false
    if (!raw || !raw.trim()) {
      loaded = true
      loadOk = false
      loadError = strings.t("status.error")
      return
    }
    try {
      var data = JSON.parse(raw)
      loaded = true
      snapshot = data
      serviceInfo = data.service || ({})
      if (!data.ok) {
        loadOk = false
        loadError = String(data.error || strings.t("status.error")).slice(0, 120)
        return
      }
      loadOk = true
      loadError = ""
      summaryInfo = data.summary || ({})
      trendList = Array.isArray(data.trend_24h) ? data.trend_24h : []
      failureList = Array.isArray(data.failures_24h) ? data.failures_24h : []
      topAiList = Array.isArray(data.top_ai) ? data.top_ai : []
      topWebList = Array.isArray(data.top_web) ? data.top_web : []
      ipList = Array.isArray(data.ips) ? data.ips : []
      releaseList = Array.isArray(data.releases) ? data.releases : []
      eventList = Array.isArray(data.recent_events) ? data.recent_events : []
    } catch (e) {
      loaded = true
      loadOk = false
      loadError = strings.t("status.error")
    }
  }

  function refresh() {
    if (snapshotProc.running) return
    busyRefresh = true
    snapshotProc.command = ["python3", root.helperPath, "snapshot"]
    snapshotProc.running = true
  }

  function copyIp(ip) {
    var val = String(ip || "").trim()
    if (!val) return
    copyProc.command = ["wl-copy", "--", val]
    copyProc.running = true
    showToast(strings.t("toast.copied").arg(val), false)
  }

  function markIp(ip, action) {
    var val = String(ip || "").trim()
    if (!val || busyMark) return
    busyMark = true
    markProc.pendingIp = val
    markProc.pendingAction = action
    markProc.command = ["python3", root.helperPath, "mark", "--ip", val, "--action", action, "--note", "omarchy-bar"]
    markProc.running = true
  }

  onPopupOpenChanged: {
    if (popupOpen) refresh()
  }

  // Background 30s local read-only poll (zero network requests)
  Timer {
    id: pollTimer
    interval: 30000
    repeat: true
    running: true
    triggeredOnStart: true
    onTriggered: root.refresh()
  }

  Timer {
    id: toastTimer
    interval: 2200
    repeat: false
    onTriggered: root.toastText = ""
  }

  Process {
    id: snapshotProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.applySnapshot(text)
    }
    onExited: function(code) {
      if (code !== 0 && root.busyRefresh) {
        root.busyRefresh = false
        if (!root.loadOk) root.loadError = strings.t("status.error")
      }
    }
  }

  Process {
    id: markProc
    property string pendingIp: ""
    property string pendingAction: ""
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.busyMark = false
        try {
          var res = JSON.parse(String(text || "{}"))
          if (res.ok) {
            root.showToast(strings.t("toast.marked").arg(markProc.pendingIp).arg(markProc.pendingAction), false)
            root.refresh()
          } else {
            root.showToast(strings.t("toast.mark_failed").arg(String(res.error || "err")), true)
          }
        } catch (e) {
          root.showToast(strings.t("toast.mark_failed").arg("parse"), true)
        }
      }
    }
    onExited: function(code) {
      if (code !== 0 && root.busyMark) {
        root.busyMark = false
        root.showToast(strings.t("toast.mark_failed").arg("exit " + code), true)
      }
    }
  }

  Process {
    id: copyProc
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barLabel
    active: root.isAlert
    useActiveColor: true
    tooltipText: root.plainTooltip(
      !root.loaded ? strings.t("status.loading")
      : (!root.loadOk ? strings.t("status.error") + ": " + root.loadError
      : strings.t("tooltip.line1").arg(root.monitorRunning ? strings.t("status.running") : strings.t("status.stopped"))
        + "\n" + strings.t("tooltip.line2").arg(String(root.aiOkCount)).arg(String(root.webOkCount))
        + "\n" + strings.t("tooltip.line3").arg(String(root.activeCount)).arg(String(root.warmCount)).arg(String(root.cooldownCount))
        + "\n" + strings.t("tooltip.line4").arg(root.pctText(root.summaryInfo.active_avail_24h)).arg(root.pctText(root.summaryInfo.peak_avail_24h))
        + "\n" + strings.t("tooltip.hint"))
    )
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) root.refresh()
      else root.popupOpen = !root.popupOpen
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(436))
    contentHeight: popup.cappedContentHeight(mainColumn.implicitHeight + popup.verticalContentInset)

    Column {
      id: mainColumn
      width: parent.width
      spacing: Style.space(8)

      // ── Header ──────────────────────────────────────────────
      RowLayout {
        width: parent.width
        spacing: Style.space(6)

        PlainText {
          text: "\u{F0160} " + strings.t("title")
          font.pixelSize: Style.font.subtitle
          font.bold: true
        }

        // Running / stopped pill
        Rectangle {
          radius: Style.space(10)
          color: Util.alpha(root.monitorRunning ? root.colorGood : root.colorBad, 0.16)
          border.width: 1
          border.color: Util.alpha(root.monitorRunning ? root.colorGood : root.colorBad, 0.45)
          implicitHeight: Style.space(20)
          implicitWidth: statusPillRow.implicitWidth + Style.space(12)

          Row {
            id: statusPillRow
            anchors.centerIn: parent
            spacing: Style.space(4)

            Rectangle {
              width: Style.space(6)
              height: Style.space(6)
              radius: width / 2
              anchors.verticalCenter: parent.verticalCenter
              color: root.monitorRunning ? root.colorGood : root.colorBad
            }

            PlainText {
              text: !root.loaded ? strings.t("status.loading")
                : (root.monitorRunning ? strings.t("status.running") : strings.t("status.stopped"))
              font.pixelSize: Style.font.caption
              color: root.monitorRunning ? root.colorGood : root.colorBad
            }
          }
        }

        Item { Layout.fillWidth: true }

        PlainText {
          visible: root.loadOk && root.serviceInfo.last_sample_age_s !== null && root.serviceInfo.last_sample_age_s !== undefined
          text: root.formatAge(root.serviceInfo.last_sample_age_s)
          font.pixelSize: Style.font.caption
          color: root.textMuted
        }

        // Refresh button
        Rectangle {
          width: Style.space(24)
          height: Style.space(24)
          radius: Style.space(6)
          color: refreshMouse.containsMouse ? root.bgSurfaceHover : root.bgSurface
          border.width: 1
          border.color: root.borderSubtle

          PlainText {
            anchors.centerIn: parent
            text: "\u21BB"
            font.pixelSize: Style.font.body
            color: root.busyRefresh ? root.colorAccent : Commons.Color.popups.text
            RotationAnimator on rotation {
              running: root.busyRefresh
              from: 0
              to: 360
              duration: 850
              loops: Animation.Infinite
            }
          }

          MouseArea {
            id: refreshMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.refresh()
          }
        }
      }

      // ── Error banner (if DB missing/unreadable) ─────────────
      Rectangle {
        visible: root.loaded && !root.loadOk
        width: parent.width
        implicitHeight: errText.implicitHeight + Style.space(12)
        radius: Style.space(6)
        color: Util.alpha(root.colorBad, 0.14)
        border.width: 1
        border.color: Util.alpha(root.colorBad, 0.4)

        PlainText {
          id: errText
          anchors.fill: parent
          anchors.margins: Style.space(6)
          text: strings.t("status.error") + ": " + root.loadError
          font.pixelSize: Style.font.bodySmall
          color: root.colorBad
          wrapMode: Text.Wrap
        }
      }

      // ── Top 3 Tabs ──────────────────────────────────────────
      Rectangle {
        width: parent.width
        height: Style.space(30)
        radius: Style.space(7)
        color: root.bgSurface
        border.width: 1
        border.color: root.borderSubtle

        Row {
          anchors.fill: parent
          anchors.margins: Style.space(2)
          spacing: Style.space(2)

          Repeater {
            model: [
              { idx: 0, label: strings.t("tab.overview") },
              { idx: 1, label: strings.t("tab.pool") + " (" + String(root.ipList.length) + ")" },
              { idx: 2, label: strings.t("tab.history") + (root.releaseList.length > 0 ? " (#" + String(root.releaseList[0].id) + ")" : "") }
            ]

            Rectangle {
              width: (parent.width - Style.space(4)) / 3
              height: parent.height
              radius: Style.space(5)
              color: root.activeTab === modelData.idx ? root.bgSurfaceStrong : (tabMouse.containsMouse ? root.bgSurfaceHover : "transparent")
              border.width: root.activeTab === modelData.idx ? 1 : 0
              border.color: Util.alpha(Commons.Color.popups.text, 0.18)

              Behavior on color {
                ColorAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic }
              }

              PlainText {
                anchors.centerIn: parent
                text: modelData.label
                font.pixelSize: Style.font.bodySmall
                font.bold: root.activeTab === modelData.idx
                color: root.activeTab === modelData.idx ? Commons.Color.popups.text : root.textMuted
              }

              MouseArea {
                id: tabMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.activeTab = modelData.idx
              }
            }
          }
        }
      }

      // ── Inline toast feedback ───────────────────────────────
      Rectangle {
        visible: root.toastText !== ""
        width: parent.width
        height: Style.space(24)
        radius: Style.space(5)
        color: Util.alpha(root.toastIsError ? root.colorBad : root.colorGood, 0.18)
        border.width: 1
        border.color: Util.alpha(root.toastIsError ? root.colorBad : root.colorGood, 0.45)

        PlainText {
          anchors.centerIn: parent
          width: parent.width - Style.space(12)
          horizontalAlignment: Text.AlignHCenter
          elide: Text.ElideRight
          text: root.toastText
          font.pixelSize: Style.font.caption
          color: root.toastIsError ? root.colorBad : root.colorGood
        }
      }

      // ════════════════════════════════════════════════════════
      // TAB 0: OVERVIEW
      // ════════════════════════════════════════════════════════
      Column {
        visible: root.activeTab === 0
        width: parent.width
        spacing: Style.space(8)

        // Pool distribution chips (4 states)
        RowLayout {
          width: parent.width
          spacing: Style.space(5)

          Repeater {
            model: [
              { label: strings.t("pool.active"), count: root.activeCount, color: root.colorGood },
              { label: strings.t("pool.warm"), count: root.warmCount, color: root.colorWarn },
              { label: strings.t("pool.cold"), count: root.coldCount, color: root.textMuted },
              { label: strings.t("pool.cooldown"), count: root.cooldownCount, color: root.colorBad }
            ]

            Rectangle {
              Layout.fillWidth: true
              height: Style.space(44)
              radius: Style.space(6)
              color: root.bgSurface
              border.width: 1
              border.color: root.borderSubtle

              Column {
                anchors.centerIn: parent
                spacing: Style.space(1)

                PlainText {
                  anchors.horizontalCenter: parent.horizontalCenter
                  text: String(modelData.count)
                  font.pixelSize: Style.font.title
                  font.bold: true
                  color: modelData.color
                }
                PlainText {
                  anchors.horizontalCenter: parent.horizontalCenter
                  text: modelData.label
                  font.pixelSize: Style.font.caption
                  color: root.textMuted
                }
              }
            }
          }
        }

        // Qualified summary strip
        Rectangle {
          width: parent.width
          height: Style.space(28)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle

          RowLayout {
            anchors.fill: parent
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            spacing: Style.space(8)

            PlainText {
              text: strings.t("pool.qualified_ai") + ": " + String(root.aiOkCount)
              font.pixelSize: Style.font.bodySmall
              font.bold: true
              color: root.aiOkCount >= 5 ? root.colorGood : root.colorBad
            }
            PlainText {
              text: "·"
              color: root.textMuted
            }
            PlainText {
              text: strings.t("pool.qualified_web") + ": " + String(root.webOkCount)
              font.pixelSize: Style.font.bodySmall
              font.bold: true
              color: root.colorAccent
            }
            Item { Layout.fillWidth: true }
            PlainText {
              text: strings.t("pool.total")
                .arg(String(root.summaryInfo.total_ips || 0))
                .arg(String(root.summaryInfo.total_samples || 0))
              font.pixelSize: Style.font.caption
              color: root.textMuted
            }
          }
        }

        // 24h availability trend chart
        Rectangle {
          width: parent.width
          implicitHeight: trendCol.implicitHeight + Style.space(14)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle

          Column {
            id: trendCol
            anchors.fill: parent
            anchors.margins: Style.space(8)
            spacing: Style.space(6)

            RowLayout {
              width: parent.width
              spacing: Style.space(6)

              PlainText {
                text: strings.t("trend.title")
                font.pixelSize: Style.font.bodySmall
                font.bold: true
              }

              Item { Layout.fillWidth: true }

              // Toggle Active / All
              Rectangle {
                height: Style.space(18)
                width: trendModeRow.implicitWidth + Style.space(4)
                radius: Style.space(4)
                color: root.bgSurfaceHover

                Row {
                  id: trendModeRow
                  anchors.centerIn: parent
                  spacing: Style.space(2)

                  Repeater {
                    model: [
                      { id: "active", label: strings.t("trend.mode_active") },
                      { id: "all", label: strings.t("trend.mode_all") }
                    ]
                    Rectangle {
                      height: Style.space(14)
                      width: tml.implicitWidth + Style.space(8)
                      radius: Style.space(3)
                      color: root.trendMode === modelData.id ? root.bgSurfaceStrong : "transparent"

                      PlainText {
                        id: tml
                        anchors.centerIn: parent
                        text: modelData.label
                        font.pixelSize: Style.font.caption - 1
                        color: root.trendMode === modelData.id ? Commons.Color.popups.text : root.textMuted
                      }
                      MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.trendMode = modelData.id
                      }
                    }
                  }
                }
              }
            }

            // Metrics row
            RowLayout {
              width: parent.width
              spacing: Style.space(10)

              PlainText {
                text: strings.t("trend.active").arg(
                  root.summaryInfo.active_avail_24h !== null && root.summaryInfo.active_avail_24h !== undefined
                    ? String(root.summaryInfo.active_avail_24h) : "--"
                )
                font.pixelSize: Style.font.caption
                color: root.availColor(root.summaryInfo.active_avail_24h)
              }
              PlainText {
                text: strings.t("trend.all").arg(
                  root.summaryInfo.avail_24h !== null && root.summaryInfo.avail_24h !== undefined
                    ? String(root.summaryInfo.avail_24h) : "--"
                )
                font.pixelSize: Style.font.caption
                color: root.textMuted
              }
              PlainText {
                text: strings.t("trend.peak").arg(
                  root.summaryInfo.peak_avail_24h !== null && root.summaryInfo.peak_avail_24h !== undefined
                    ? String(root.summaryInfo.peak_avail_24h) : "--"
                )
                font.pixelSize: Style.font.caption
                color: root.availColor(root.summaryInfo.peak_avail_24h)
              }
              Item { Layout.fillWidth: true }
            }

            // 24 vertical bars
            Item {
              width: parent.width
              height: Style.space(42)

              Row {
                anchors.fill: parent
                spacing: Style.space(2)

                Repeater {
                  model: root.trendList

                  Item {
                    readonly property var bucket: modelData
                    readonly property var rateVal: root.trendMode === "active" ? bucket.active_rate : bucket.rate
                    readonly property real ratio: (rateVal === null || rateVal === undefined) ? 0 : Math.max(0.06, Math.min(1, Number(rateVal) / 100))

                    width: Math.max(2, (parent.width - Style.space(2) * 23) / 24)
                    height: parent.height

                    // Track background
                    Rectangle {
                      anchors.fill: parent
                      radius: 2
                      color: Util.alpha(Commons.Color.popups.text, 0.06)
                    }

                    // Filled bar
                    Rectangle {
                      anchors.left: parent.left
                      anchors.right: parent.right
                      anchors.bottom: parent.bottom
                      height: (rateVal === null || rateVal === undefined) ? 0 : Math.max(3, parent.height * ratio)
                      radius: 2
                      color: root.availColor(rateVal)

                      Behavior on height {
                        NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic }
                      }
                    }
                  }
                }
              }
            }

            // Axis hint (oldest -> middle -> newest)
            RowLayout {
              width: parent.width
              PlainText {
                text: root.trendList.length > 0 ? String(root.trendList[0].hour || "") + ":00" : ""
                font.pixelSize: Style.font.caption - 1
                color: root.textMuted
              }
              Item { Layout.fillWidth: true }
              PlainText {
                text: root.trendList.length > 12 ? String(root.trendList[12].hour || "") + ":00" : ""
                font.pixelSize: Style.font.caption - 1
                color: root.textMuted
              }
              Item { Layout.fillWidth: true }
              PlainText {
                text: root.trendList.length > 0 ? String(root.trendList[root.trendList.length - 1].hour || "") + ":00" : ""
                font.pixelSize: Style.font.caption - 1
                color: root.textMuted
              }
            }
          }
        }

        // Top 24h failures
        Rectangle {
          width: parent.width
          implicitHeight: failCol.implicitHeight + Style.space(14)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle

          Column {
            id: failCol
            anchors.fill: parent
            anchors.margins: Style.space(8)
            spacing: Style.space(4)

            PlainText {
              text: strings.t("fail.title")
              font.pixelSize: Style.font.bodySmall
              font.bold: true
            }

            PlainText {
              visible: root.failureList.length === 0
              text: strings.t("fail.none")
              font.pixelSize: Style.font.caption
              color: root.textMuted
            }

            Repeater {
              model: root.failureList.slice(0, 5)

              RowLayout {
                width: parent.width
                spacing: Style.space(6)

                PlainText {
                  Layout.preferredWidth: Style.space(138)
                  elide: Text.ElideRight
                  text: String(modelData.key || "")
                  font.pixelSize: Style.font.caption
                }

                Item {
                  Layout.fillWidth: true
                  height: Style.space(6)

                  Rectangle {
                    anchors.fill: parent
                    radius: 3
                    color: Util.alpha(Commons.Color.popups.text, 0.08)
                  }
                  Rectangle {
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    width: Math.max(4, parent.width * (Number(modelData.count || 0) / root.maxFailureCount))
                    radius: 3
                    color: String(modelData.probe || "") === "gemini" || String(modelData.probe || "") === "google_cc"
                      ? root.colorBad : root.colorWarn
                  }
                }

                PlainText {
                  Layout.preferredWidth: Style.space(40)
                  horizontalAlignment: Text.AlignRight
                  text: String(modelData.count || 0)
                  font.pixelSize: Style.font.caption
                  color: root.textMuted
                }
              }
            }
          }
        }

        // Top 5 AI / WEB toggleable table
        Rectangle {
          width: parent.width
          implicitHeight: topCol.implicitHeight + Style.space(14)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle

          Column {
            id: topCol
            anchors.fill: parent
            anchors.margins: Style.space(8)
            spacing: Style.space(4)

            RowLayout {
              width: parent.width
              spacing: Style.space(6)

              PlainText {
                text: root.topMode === "ai" ? strings.t("top.ai") : strings.t("top.web")
                font.pixelSize: Style.font.bodySmall
                font.bold: true
              }
              PlainText {
                text: strings.t("top.hint")
                font.pixelSize: Style.font.caption - 1
                color: root.textMuted
              }
              Item { Layout.fillWidth: true }

              Rectangle {
                height: Style.space(18)
                width: topSwitchRow.implicitWidth + Style.space(4)
                radius: Style.space(4)
                color: root.bgSurfaceHover

                Row {
                  id: topSwitchRow
                  anchors.centerIn: parent
                  spacing: Style.space(2)
                  Repeater {
                    model: ["ai", "web"]
                    Rectangle {
                      height: Style.space(14)
                      width: Style.space(32)
                      radius: Style.space(3)
                      color: root.topMode === modelData ? root.bgSurfaceStrong : "transparent"

                      PlainText {
                        anchors.centerIn: parent
                        text: modelData.toUpperCase()
                        font.pixelSize: Style.font.caption - 1
                        font.bold: root.topMode === modelData
                        color: root.topMode === modelData ? Commons.Color.popups.text : root.textMuted
                      }
                      MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.topMode = modelData
                      }
                    }
                  }
                }
              }
            }

            PlainText {
              visible: (root.topMode === "ai" ? root.topAiList : root.topWebList).length === 0
              text: strings.t("top.empty")
              font.pixelSize: Style.font.caption
              color: root.textMuted
            }

            Repeater {
              model: root.topMode === "ai" ? root.topAiList : root.topWebList

              Rectangle {
                width: parent.width
                height: modelData.node_label ? Style.space(36) : Style.space(24)
                radius: Style.space(4)
                color: topRowMouse.containsMouse ? root.bgSurfaceHover : "transparent"

                Column {
                  anchors.left: parent.left
                  anchors.right: parent.right
                  anchors.verticalCenter: parent.verticalCenter
                  anchors.leftMargin: Style.space(4)
                  anchors.rightMargin: Style.space(4)
                  spacing: 1

                  RowLayout {
                    width: parent.width
                    spacing: Style.space(6)

                    PlainText {
                      Layout.preferredWidth: Style.space(116)
                      elide: Text.ElideRight
                      text: String(modelData.ip || "")
                      font.pixelSize: Style.font.bodySmall
                    }
                    PlainText {
                      Layout.preferredWidth: Style.space(58)
                      text: String(modelData.cc || "--") + "/" + String(modelData.colo || "--")
                      font.pixelSize: Style.font.caption
                      color: root.textMuted
                    }
                    PlainText {
                      Layout.preferredWidth: Style.space(36)
                      horizontalAlignment: Text.AlignRight
                      text: String(modelData.avail || 0) + "%"
                      font.pixelSize: Style.font.caption
                      color: root.availColor(modelData.avail)
                    }
                    PlainText {
                      Layout.fillWidth: true
                      horizontalAlignment: Text.AlignRight
                      text: modelData.p50 ? String(modelData.p50) + "ms" : "--"
                      font.pixelSize: Style.font.caption
                      color: root.textMuted
                    }
                    PlainText {
                      Layout.preferredWidth: Style.space(44)
                      horizontalAlignment: Text.AlignRight
                      font.pixelSize: Style.font.bodySmall
                      font.bold: true
                      color: root.topMode === "ai" ? root.colorGood : root.colorAccent
                      text: root.topMode === "ai"
                        ? "A" + Number(modelData.ai_score || 0).toFixed(1)
                        : "W" + Number(modelData.web_score || 0).toFixed(1)
                    }
                  }

                  PlainText {
                    visible: !!modelData.node_label
                    width: parent.width
                    elide: Text.ElideRight
                    text: String(modelData.node_label || "")
                    font.pixelSize: Style.font.caption - 1
                    color: root.colorAccent
                  }
                }

                MouseArea {
                  id: topRowMouse
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.copyIp(modelData.ip)
                }
              }
            }
          }
        }
      }

      // ════════════════════════════════════════════════════════
      // TAB 1: IP POOL (search + filters + inline mark actions)
      // ════════════════════════════════════════════════════════
      Column {
        visible: root.activeTab === 1
        width: parent.width
        spacing: Style.space(6)

        // Search box
        Rectangle {
          width: parent.width
          height: Style.space(28)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: searchInput.activeFocus ? Util.alpha(root.colorAccent, 0.7) : root.borderSubtle

          RowLayout {
            anchors.fill: parent
            anchors.leftMargin: Style.space(8)
            anchors.rightMargin: Style.space(8)
            spacing: Style.space(6)

            Item {
              Layout.fillWidth: true
              Layout.fillHeight: true

              PlainText {
                anchors.verticalCenter: parent.verticalCenter
                visible: root.searchText === ""
                text: strings.t("search.placeholder")
                font.pixelSize: Style.font.bodySmall
                color: root.textMuted
              }

              TextInput {
                id: searchInput
                anchors.fill: parent
                verticalAlignment: TextInput.AlignVCenter
                color: Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                clip: true
                text: root.searchText
                onTextChanged: root.searchText = text
              }
            }

            PlainText {
              visible: root.searchText !== ""
              text: "×"
              font.pixelSize: Style.font.body
              color: root.textMuted
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  root.searchText = ""
                  searchInput.text = ""
                }
              }
            }
          }
        }

        // Filter chips
        Flow {
          width: parent.width
          spacing: Style.space(4)

          Repeater {
            model: [
              { id: "all", label: strings.t("filter.all") },
              { id: "live", label: strings.t("filter.live") + (root.summaryInfo.live_count ? " (" + String(root.summaryInfo.live_count) + ")" : "") },
              { id: "ai", label: strings.t("filter.ai") },
              { id: "web", label: strings.t("filter.web") },
              { id: "active", label: strings.t("filter.active") },
              { id: "warm", label: strings.t("filter.warm") },
              { id: "cooldown", label: strings.t("filter.cooldown") },
              { id: "marked", label: strings.t("filter.marked") }
            ]

            Rectangle {
              height: Style.space(22)
              width: flLbl.implicitWidth + Style.space(12)
              radius: Style.space(11)
              color: root.poolFilter === modelData.id ? Util.alpha(root.colorAccent, 0.24) : root.bgSurface
              border.width: 1
              border.color: root.poolFilter === modelData.id ? Util.alpha(root.colorAccent, 0.65) : root.borderSubtle

              PlainText {
                id: flLbl
                anchors.centerIn: parent
                text: modelData.label
                font.pixelSize: Style.font.caption
                font.bold: root.poolFilter === modelData.id
                color: root.poolFilter === modelData.id ? Commons.Color.popups.text : root.textMuted
              }

              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.poolFilter = modelData.id
              }
            }
          }
        }

        // Count line
        PlainText {
          text: String(root.filteredIps.length) + " / " + String(root.ipList.length)
          font.pixelSize: Style.font.caption
          color: root.textMuted
        }

        // Scrollable IP ListView
        Rectangle {
          width: parent.width
          height: Style.space(356)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle
          clip: true

          PlainText {
            visible: root.filteredIps.length === 0
            anchors.centerIn: parent
            text: strings.t("pool.empty")
            font.pixelSize: Style.font.bodySmall
            color: root.textMuted
          }

          ListView {
            id: poolListView
            anchors.fill: parent
            anchors.margins: Style.space(4)
            model: root.filteredIps
            spacing: Style.space(3)
            clip: true
            boundsBehavior: Flickable.StopAtBounds

            delegate: Rectangle {
              readonly property var item: modelData
              readonly property bool expanded: root.selectedIp === item.ip
              width: poolListView.width
              height: ipRowCol.implicitHeight + Style.space(8)
              radius: Style.space(5)
              color: expanded ? root.bgSurfaceStrong : (ipMouse.containsMouse ? root.bgSurfaceHover : "transparent")
              border.width: expanded ? 1 : 0
              border.color: Util.alpha(Commons.Color.popups.text, 0.22)

              Column {
                id: ipRowCol
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Style.space(4)
                spacing: Style.space(4)

                // Main row
                Item {
                  width: parent.width
                  height: item.node_label ? Style.space(42) : Style.space(30)

                  MouseArea {
                    id: ipMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.selectedIp = expanded ? "" : item.ip
                  }

                  Column {
                    anchors.fill: parent
                    spacing: 1

                    RowLayout {
                      width: parent.width
                      spacing: Style.space(5)

                      Rectangle {
                        width: Style.space(6)
                        height: Style.space(6)
                        radius: width / 2
                        color: root.tierColor(item.tier)
                      }

                      PlainText {
                        text: String(item.ip || "")
                        font.pixelSize: Style.font.bodySmall
                        font.bold: item.manual_tag === "pinned" || item.in_release
                      }

                      // Live badge pill
                      Rectangle {
                        visible: !!item.in_release
                        height: Style.space(14)
                        width: liveTxt.implicitWidth + Style.space(8)
                        radius: Style.space(7)
                        color: Util.alpha(root.colorAccent, 0.22)

                        PlainText {
                          id: liveTxt
                          anchors.centerIn: parent
                          text: strings.t("filter.live")
                          font.pixelSize: Style.font.caption - 1
                          color: root.colorAccent
                        }
                      }

                      // Manual tag pill
                      Rectangle {
                        visible: !!item.manual_tag
                        height: Style.space(14)
                        width: tagTxt.implicitWidth + Style.space(8)
                        radius: Style.space(7)
                        color: item.manual_tag.indexOf("bad_") === 0
                          ? Util.alpha(root.colorBad, 0.25)
                          : Util.alpha(root.colorAccent, 0.25)

                        PlainText {
                          id: tagTxt
                          anchors.centerIn: parent
                          text: root.tagLabel(item.manual_tag)
                          font.pixelSize: Style.font.caption - 1
                          color: item.manual_tag.indexOf("bad_") === 0 ? root.colorBad : root.colorAccent
                        }
                      }

                      Item { Layout.fillWidth: true }

                      PlainText {
                        text: "W" + Number(item.web_score || 0).toFixed(0)
                        font.pixelSize: Style.font.caption
                        color: item.web_ok ? root.colorAccent : root.textMuted
                      }
                      PlainText {
                        text: "A" + Number(item.ai_score || 0).toFixed(0)
                        font.pixelSize: Style.font.caption
                        font.bold: item.ai_ok
                        color: item.ai_ok ? root.colorGood : root.textMuted
                      }
                    }

                    PlainText {
                      visible: !!item.node_label
                      width: parent.width
                      elide: Text.ElideRight
                      text: String(item.node_label || "")
                      font.pixelSize: Style.font.caption - 1
                      color: root.colorAccent
                    }

                    RowLayout {
                      width: parent.width
                      spacing: Style.space(6)

                      PlainText {
                        text: String(item.cc || "--") + "/" + String(item.colo || "--")
                        font.pixelSize: Style.font.caption - 1
                        color: root.textMuted
                      }
                      PlainText {
                        text: "av=" + String(item.avail || 0) + "%"
                        font.pixelSize: Style.font.caption - 1
                        color: root.availColor(item.avail)
                      }
                      PlainText {
                        text: item.p50 ? String(item.p50) + "ms" : "--"
                        font.pixelSize: Style.font.caption - 1
                        color: root.textMuted
                      }
                      PlainText {
                        visible: item.speed > 0
                        text: Number(item.speed).toFixed(1) + "M"
                        font.pixelSize: Style.font.caption - 1
                        color: root.textMuted
                      }
                      Item { Layout.fillWidth: true }
                      PlainText {
                        text: String(item.gem_status || "-")
                        font.pixelSize: Style.font.caption - 1
                        color: item.gem_status === "normal" ? root.colorGood
                          : (item.gem_status === "blocked" ? root.colorBad : root.textMuted)
                      }
                    }
                  }
                }

                // Expanded inline actions (mark.py + copy)
                Flow {
                  visible: expanded
                  width: parent.width
                  spacing: Style.space(4)

                  Repeater {
                    model: [
                      { kind: "mark", act: "pin", label: strings.t("action.pin"), col: root.colorAccent },
                      { kind: "mark", act: "good", label: strings.t("action.good"), col: root.colorGood },
                      { kind: "mark", act: "bad_gemini", label: strings.t("action.bad_gemini"), col: root.colorWarn },
                      { kind: "mark", act: "bad_dead", label: strings.t("action.bad_dead"), col: root.colorBad },
                      { kind: "mark", act: "clear", label: strings.t("action.clear"), col: root.textMuted },
                      { kind: "copy", act: "copy", label: strings.t("action.copy"), col: Commons.Color.popups.text }
                    ]

                    Rectangle {
                      height: Style.space(22)
                      width: actTxt.implicitWidth + Style.space(12)
                      radius: Style.space(4)
                      color: actMouse.containsMouse ? Util.alpha(modelData.col, 0.28) : Util.alpha(modelData.col, 0.14)
                      border.width: 1
                      border.color: Util.alpha(modelData.col, 0.45)

                      PlainText {
                        id: actTxt
                        anchors.centerIn: parent
                        text: modelData.label
                        font.pixelSize: Style.font.caption
                        color: modelData.col
                      }

                      MouseArea {
                        id: actMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                          if (modelData.kind === "copy") root.copyIp(item.ip)
                          else root.markIp(item.ip, modelData.act)
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }

      // ════════════════════════════════════════════════════════
      // TAB 2: HISTORY (Release snapshots + Recent L2/failures)
      // ════════════════════════════════════════════════════════
      Column {
        visible: root.activeTab === 2
        width: parent.width
        spacing: Style.space(6)

        // Sub-toggle
        Row {
          spacing: Style.space(4)

          Repeater {
            model: [
              { id: "releases", label: strings.t("history.releases") + " (" + String(root.releaseList.length) + ")" },
              { id: "events", label: strings.t("history.events") + " (" + String(root.eventList.length) + ")" }
            ]

            Rectangle {
              height: Style.space(24)
              width: hLbl.implicitWidth + Style.space(16)
              radius: Style.space(5)
              color: root.historyMode === modelData.id ? Util.alpha(root.colorAccent, 0.24) : root.bgSurface
              border.width: 1
              border.color: root.historyMode === modelData.id ? Util.alpha(root.colorAccent, 0.65) : root.borderSubtle

              PlainText {
                id: hLbl
                anchors.centerIn: parent
                text: modelData.label
                font.pixelSize: Style.font.caption
                font.bold: root.historyMode === modelData.id
                color: root.historyMode === modelData.id ? Commons.Color.popups.text : root.textMuted
              }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.historyMode = modelData.id
              }
            }
          }
        }

        // Releases list
        Rectangle {
          visible: root.historyMode === "releases"
          width: parent.width
          height: Style.space(396)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle
          clip: true

          PlainText {
            visible: root.releaseList.length === 0
            anchors.centerIn: parent
            text: strings.t("history.empty_releases")
            font.pixelSize: Style.font.bodySmall
            color: root.textMuted
          }

          ListView {
            id: relListView
            anchors.fill: parent
            anchors.margins: Style.space(4)
            model: root.releaseList
            spacing: Style.space(4)
            clip: true
            boundsBehavior: Flickable.StopAtBounds

            delegate: Rectangle {
              readonly property var rel: modelData
              readonly property bool expanded: root.selectedReleaseId === rel.id
              width: relListView.width
              height: relCol.implicitHeight + Style.space(12)
              radius: Style.space(5)
              color: expanded ? root.bgSurfaceStrong : (relMouse.containsMouse ? root.bgSurfaceHover : Util.alpha(Commons.Color.popups.text, 0.03))
              border.width: 1
              border.color: expanded ? Util.alpha(Commons.Color.popups.text, 0.24) : root.borderSubtle

              Column {
                id: relCol
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Style.space(6)
                spacing: Style.space(4)

                Item {
                  width: parent.width
                  height: Style.space(32)

                  MouseArea {
                    id: relMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.selectedReleaseId = expanded ? -1 : rel.id
                  }

                  Column {
                    anchors.fill: parent
                    spacing: 2

                    RowLayout {
                      width: parent.width
                      spacing: Style.space(6)

                      PlainText {
                        text: "#" + String(rel.id)
                        font.pixelSize: Style.font.bodySmall
                        font.bold: true
                        color: root.colorAccent
                      }
                      PlainText {
                        text: String(rel.time || "")
                        font.pixelSize: Style.font.caption
                        color: root.textMuted
                      }
                      Item { Layout.fillWidth: true }
                      PlainText {
                        visible: (rel.added_count || 0) > 0
                        text: "+" + String(rel.added_count)
                        font.pixelSize: Style.font.caption
                        color: root.colorGood
                      }
                      PlainText {
                        visible: (rel.removed_count || 0) > 0
                        text: "-" + String(rel.removed_count)
                        font.pixelSize: Style.font.caption
                        color: root.colorBad
                      }
                      PlainText {
                        text: strings.t("history.nodes").arg(String(rel.count || 0))
                        font.pixelSize: Style.font.caption
                        color: root.textMuted
                      }
                    }

                    PlainText {
                      width: parent.width
                      elide: Text.ElideRight
                      text: String(rel.summary || rel.target || "")
                      font.pixelSize: Style.font.caption
                      color: Commons.Color.popups.text
                    }
                  }
                }

                // Expanded diff + preview
                Column {
                  visible: expanded
                  width: parent.width
                  spacing: Style.space(3)

                  Rectangle {
                    width: parent.width
                    height: 1
                    color: root.borderSubtle
                  }

                  PlainText {
                    visible: rel.added && rel.added.length > 0
                    width: parent.width
                    wrapMode: Text.Wrap
                    text: strings.t("history.added") + ": " + (rel.added || []).join(", ")
                    font.pixelSize: Style.font.caption - 1
                    color: root.colorGood
                  }
                  PlainText {
                    visible: rel.removed && rel.removed.length > 0
                    width: parent.width
                    wrapMode: Text.Wrap
                    text: strings.t("history.removed") + ": " + (rel.removed || []).join(", ")
                    font.pixelSize: Style.font.caption - 1
                    color: root.colorBad
                  }

                  Repeater {
                    model: rel.preview || []
                    Item {
                      width: parent.width
                      height: Style.space(16)

                      RowLayout {
                        anchors.fill: parent
                        spacing: Style.space(6)
                        PlainText {
                          text: String(modelData.ip || "")
                          font.pixelSize: Style.font.caption - 1
                        }
                        PlainText {
                          Layout.fillWidth: true
                          elide: Text.ElideRight
                          text: String(modelData.label || "")
                          font.pixelSize: Style.font.caption - 1
                          color: root.textMuted
                        }
                      }

                      MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.copyIp(modelData.ip)
                      }
                    }
                  }
                }
              }
            }
          }
        }

        // Recent events & L2 checks list
        Rectangle {
          visible: root.historyMode === "events"
          width: parent.width
          height: Style.space(396)
          radius: Style.space(6)
          color: root.bgSurface
          border.width: 1
          border.color: root.borderSubtle
          clip: true

          PlainText {
            visible: root.eventList.length === 0
            anchors.centerIn: parent
            text: strings.t("history.empty_events")
            font.pixelSize: Style.font.bodySmall
            color: root.textMuted
          }

          ListView {
            id: evtListView
            anchors.fill: parent
            anchors.margins: Style.space(4)
            model: root.eventList
            spacing: Style.space(2)
            clip: true
            boundsBehavior: Flickable.StopAtBounds

            delegate: Rectangle {
              readonly property var ev: modelData
              width: evtListView.width
              height: Style.space(26)
              radius: Style.space(4)
              color: evtMouse.containsMouse ? root.bgSurfaceHover : "transparent"

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(6)
                anchors.rightMargin: Style.space(6)
                spacing: Style.space(5)

                Rectangle {
                  width: Style.space(6)
                  height: Style.space(6)
                  radius: width / 2
                  color: ev.ok ? root.colorGood : root.colorBad
                }
                PlainText {
                  Layout.preferredWidth: Style.space(54)
                  text: String(ev.time || "")
                  font.pixelSize: Style.font.caption - 1
                  color: root.textMuted
                }
                PlainText {
                  Layout.preferredWidth: Style.space(104)
                  elide: Text.ElideRight
                  text: String(ev.ip || "")
                  font.pixelSize: Style.font.caption
                }
                PlainText {
                  Layout.fillWidth: true
                  elide: Text.ElideRight
                  text: String(ev.probe || "") + ":" + String(ev.status || "") + (ev.region ? "(" + ev.region + ")" : "")
                  font.pixelSize: Style.font.caption - 1
                  color: ev.ok ? root.colorGood : root.colorWarn
                }
                PlainText {
                  visible: ev.ms !== null && ev.ms !== undefined
                  text: String(ev.ms) + "ms"
                  font.pixelSize: Style.font.caption - 1
                  color: root.textMuted
                }
              }

              MouseArea {
                id: evtMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.copyIp(ev.ip)
              }
            }
          }
        }
      }
    }
  }
}
