import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import HydraBio.Microscope 1.0
import "../Config"

// GIS Deposition activity.
//
// Deposits material on the grid using the GIS at a saved stage
// position. The activity exposes:
//   • a position ComboBox sourced from the StagePositions controller,
//     with a HolderChip beside it naming the holder the selected
//     position was saved with (the holder the run selects to get there)
//   • a duration spin box (seconds)
//   • a chamber recovery spin box (seconds)
//   • the Scan During Deposition section: a checkbox and, below it,
//     the beam, its species / voltage / current, the field width,
//     resolution, dwell, frame time, scan delay and scan time. The
//     rows are disabled (not hidden) while the box is unticked, and
//     the box itself is greyed out and unticked below a 3 s duration.
//
// Per-instance state model: same pattern as SputterCoat.qml. Multiple
// GIS Deposition instances can exist on the Cryo page; each is keyed
// by `instanceId` and binds two-way to its model row through the
// CryoActivitiesController.
//
// Position binding:
//
//   The position is stored as an opaque id (see SavedStagePosition.id),
//   not as an index. Rationale: positions can be reordered, renamed,
//   added, or removed — the index of a given position can shift.
//   Storing the id means a saved Cryo workflow keeps pointing at the
//   same physical position across all those operations. The QML
//   ComboBox's currentIndex is derived from the id at bind time.
//
//   When a referenced position is deleted from the Stage Positions
//   list, the saved id becomes stale. The ComboBox shows no current
//   selection (currentIndex = -1) and the workflow refuses to start
//   activities with unselected positions. This is detected at Start
//   time, not eagerly — see the comment on
//   defaults.GIS_DEPOSITION_POSITION_ID_DEFAULT.
//
// Scan settings:
//
//   Each beam keeps its own values in the record (species and current
//   for the FIB, voltage and current for the SEM, a field width per
//   beam), so switching beams loses nothing. The combo boxes whose
//   lists change with the beam or species use Binding elements for
//   their currentIndex, which re-assert after a user selection; the
//   controller's setters validate and persist every change.

GroupBox {

    id: root

    // --- Per-instance binding ---
    property string instanceId: ""

    // Model-row sourced parameter values.
    property string positionId: ""
    property int duration: 0
    property int chamberRecovery: 0
    property bool scanEnabled: false
    property string scanBeam: "fib"
    property int scanIonSpeciesIndex: 0
    property real scanFibCurrentA: 0        // amperes
    property real scanSemVoltageV: 0        // volts
    property real scanSemCurrentA: 0        // amperes
    property real scanFibHfwM: 0            // metres
    property real scanSemHfwM: 0            // metres
    property string scanResolution: ""
    property real scanDwellS: 0             // seconds
    property int scanDelayS: 0
    property bool scanAcb: true

    readonly property bool isSem: scanBeam === "sem"
    readonly property bool scanAllowed:
        duration >= appController.cryoActivities.scanMinDuration
    // The rows below the checkbox follow the box: shown only while it
    // is ticked (or always, greyed out, with AppConfig.scanRowsAlwaysShown).
    readonly property bool scanRowsEnabled: scanEnabled && scanAllowed
    readonly property bool scanRowsShown:
        scanRowsEnabled || AppConfig.scanRowsAlwaysShown

    Component.onCompleted: {
        if (!root.instanceId) return
        if (!root.positionsModel) return
        if (root.positionsModel.count === 0) return
        if (root.positionsModel.find_index_by_id(root.positionId) >= 0) return

        const rec = root.positionsModel.get(0)
        if (rec && rec.id) {
            appController.cryoActivities.set_gis_position_id(
                root.instanceId, rec.id
            )
        }
    }

    // --- Stage positions model ---
    readonly property var positionsModel:
        appController.stagePositions
            ? appController.stagePositions.model
            : null

    // --- Activity header summary ---
    //
    // Two parts: the position name, which elides first when the header
    // is short of room, and a tail that elides only after it: the
    // duration and, while the scan is on, the beam and its settings, e.g.
    // "Grid 1, 90s, SEM, 2 kV, 25 pA" or "Grid 1, 90s, FIB, Xenon,
    // 0.12 µA".
    //
    // The position name is derived from the current id by looking it
    // up in the positions model. If the id isn't found (e.g. the
    // position was deleted) the summary shows "—" so the user notices
    // something is wrong without the activity silently looking valid.
    //
    // The _modelRevision counter forces the binding to re-evaluate
    // whenever positions are added, removed, renamed, or reset.
    // Without it, the binding only depends on positionsModel and
    // positionId — neither of which change when a position is renamed
    // or when a position with a *different* id is deleted (the
    // model's row count drops but our id-based lookup wouldn't be
    // invalidated). Reading _modelRevision (a "binding witness") is a
    // common QML pattern for tying a function-call result to an
    // external event source.
    readonly property string _positionName: {
        const _ = root._modelRevision   // dependency anchor
        if (!positionsModel || !positionId) return ""
        const idx = positionsModel.find_index_by_id(positionId)
        if (idx < 0) return ""
        return positionsModel.get(idx).name
    }

    readonly property string parameterSummary: _positionName || "—"

    readonly property string parameterSummaryTail:
        ", " + duration + "s"
        + (scanRowsEnabled ? ", " + _scanSummary : "")

    // The beam and its settings as the combo boxes show them; "—"
    // stands in for a stored value that matches no list entry.
    readonly property string _scanSummary: {
        const current = _currentIndex >= 0
                        ? _currentList[_currentIndex].display : "—"
        if (isSem) {
            const voltage = _semVoltageIndex >= 0
                ? MicroscopeBounds.scanSemVoltages[_semVoltageIndex].display + " kV"
                : "—"
            return "SEM, " + voltage + ", " + current
        }
        return "FIB, " + (_species ? _species.name : "—") + ", " + current
    }

    // Holder info of the selected position ({holder, tag,
    // needsConfirmation}), or null when the id doesn't resolve. Anchored
    // on _modelRevision like _positionName, so Update Position (which
    // records a new holder) refreshes the chip.
    readonly property var _positionHolder: {
        const _ = root._modelRevision   // dependency anchor
        if (!positionsModel || !positionId) return null
        const idx = positionsModel.find_index_by_id(positionId)
        if (idx < 0) return null
        return positionsModel.holder_info(idx)
    }

    // ----------------------------------------------------------------------
    // Model-revision counter — bumped whenever the positions model
    // changes (rows added, removed, reordered, or data updated). The
    // _positionName binding reads this so it re-evaluates on each
    // change, picking up renames and deletions of the position this
    // activity references.
    // ----------------------------------------------------------------------
    property int _modelRevision: 0

    Connections {
        target: root.positionsModel
        ignoreUnknownSignals: true
        function onDataChanged()    { root._modelRevision++ }
        function onRowsInserted()   { root._modelRevision++ }
        function onRowsRemoved()    { root._modelRevision++ }
        function onModelReset()     { root._modelRevision++ }
    }

    // --- Scan catalogue lookups ---

    // Tolerance for matching a stored current (amperes) to a list
    // entry; sub-picoampere drift from JSON round-tripping is far
    // below it and the smallest list step is well above it.
    readonly property real _currentMatchToleranceA: 0.1e-12
    // The SEM voltage list steps by 500 V or more.
    readonly property real _semVoltageMatchToleranceV: 0.5

    function _indexByValue(list, value, tolerance) {
        if (!list) return -1
        for (let i = 0; i < list.length; ++i) {
            if (Math.abs(list[i].value - value) <= tolerance) return i
        }
        return -1
    }

    function _indexByKey(list, key, wanted) {
        if (!list) return -1
        for (let i = 0; i < list.length; ++i) {
            if (list[i][key] === wanted) return i
        }
        return -1
    }

    readonly property var _species:
        MicroscopeBounds.sputterIonSpecies[scanIonSpeciesIndex]
    readonly property var _currentList:
        isSem ? MicroscopeBounds.scanSemCurrents
              : (_species ? _species.beamCurrents : [])
    readonly property real _currentA: isSem ? scanSemCurrentA : scanFibCurrentA
    // List positions of the stored values (-1 when a value matches no
    // entry), shared by the combo boxes and the header summary.
    readonly property int _currentIndex:
        _indexByValue(_currentList, _currentA, _currentMatchToleranceA)
    readonly property int _semVoltageIndex:
        _indexByValue(MicroscopeBounds.scanSemVoltages, scanSemVoltageV,
                      _semVoltageMatchToleranceV)
    readonly property real _hfwM: isSem ? scanSemHfwM : scanFibHfwM
    readonly property int _hfwMaxUm:
        isSem ? MicroscopeBounds.scanSemHfwMaxUm : MicroscopeBounds.scanFibHfwMaxUm
    // The timing rules live in Python (cryo/scan_timing.py); the
    // controller exposes them for the two read-only rows.
    readonly property real _frameTimeS:
        appController.cryoActivities.frame_time_s(scanResolution, scanDwellS)
    readonly property int _scanTimeS:
        appController.cryoActivities.scan_time(duration, scanDelayS)

    Layout.fillWidth: true
    focusPolicy: Qt.StrongFocus
    background: Rectangle {
        anchors.fill: parent
        color: "transparent"
    }

    GridLayout {

        id: grid
        anchors.fill: parent
        columns: 2
        rowSpacing: AppConfig.activityFormRowSpacing
        columnSpacing: AppConfig.activityFormColumnSpacing

        // The control rows' height, so the read-only rows (High
        // Voltage for the FIB, Frame Time, Scan Time) sit at the same
        // pitch, and one width for every spin box (the widest sets it).
        readonly property int controlRowHeight: durationSpinBox.implicitHeight
        readonly property int spinBoxWidth: Math.max(
            durationSpinBox.implicitWidth, chamberRecoverySpinBox.implicitWidth,
            hfwSpinBox.implicitWidth, dwellSpinBox.implicitWidth,
            scanDelaySpinBox.implicitWidth)

        // ---- Row 1: Stage position ----

        ToolTippedLabel {
            id: positionLabel
            text: "Position"
            toolTipText: Strings.positionLabelTooltip
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            spacing: 6

            // The holder the selected position was saved with.
            HolderChip {
                id: positionHolderChip
                Layout.alignment: Qt.AlignVCenter
                visible: root._positionHolder !== null
                holder: root._positionHolder ? root._positionHolder.holder : ""
                tag: root._positionHolder ? root._positionHolder.tag : ""
                needsConfirmation: root._positionHolder
                                   ? root._positionHolder.needsConfirmation
                                   : false
            }

            ComboBox {
                id: positionComboBox
                Layout.alignment: Qt.AlignVCenter
                // The remaining width beside the chip: the label column
                // is set by the widest label (Scan During Deposition).
                Layout.fillWidth: true
                model: root.positionsModel
                textRole: "name"

                // The current index is derived from positionId — but only
                // when the model and id are both available. Re-evaluates
                // whenever positionsModel.count changes (i.e. positions
                // added / removed) or when our positionId changes.
                currentIndex: {
                    if (!root.positionsModel || !root.positionId) return -1
                    return root.positionsModel.find_index_by_id(root.positionId)
                }

                onActivated: {
                    if (!root.instanceId || !root.positionsModel) return
                    const rec = root.positionsModel.get(currentIndex)
                    if (rec && rec.id) {
                        appController.cryoActivities.set_gis_position_id(
                            root.instanceId, rec.id
                        )
                    }
                }
            }
        }

        // ---- Row 2: Duration ----

        ToolTippedLabel {
            id: durationLabel
            text: "Duration (s)"
            toolTipText: Strings.gisDepositionDurationLabelTooltip
        }

        CustomSpinBox {
            id: durationSpinBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: grid.spinBoxWidth
            from: appController.cryoActivities.gisDurationMin
            to: appController.cryoActivities.gisDurationMax
            value: root.duration
            editable: true
            showArrows: true
            onValueModified: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_duration(
                        root.instanceId, value
                    )
                }
            }
        }

        // ---- Row 3: Chamber recovery ----

        ToolTippedLabel {
            id: chamberRecoveryLabel
            text: "Chamber Recovery (s)"
            toolTipText: Strings.chamberRecoveryLabelTooltip
        }

        CustomSpinBox {
            id: chamberRecoverySpinBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: grid.spinBoxWidth
            from: appController.cryoActivities.chamberRecoveryMin
            to: appController.cryoActivities.chamberRecoveryMax
            value: root.chamberRecovery
            editable: true
            showArrows: true
            onValueModified: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_chamber_recovery(
                        root.instanceId, value
                    )
                }
            }
        }

        // ---- Divider ----

        Rectangle {
            Layout.columnSpan: 2
            Layout.fillWidth: true
            Layout.topMargin: AppConfig.scanSectionGap
            Layout.bottomMargin: AppConfig.scanSectionGap
            height: 1
            color: AppConfig.scanSectionDividerColor
        }

        // ---- Row 4: Scan During Deposition ----
        //
        // The widest label of the card and always shown, so the label
        // column (and the Position combo box beside it) keeps one width
        // whether or not the scan rows are shown.

        ToolTippedLabel {
            id: scanLabel
            text: "Scan During Deposition"
            toolTipText: Strings.scanDuringDepositionLabelTooltip.arg(
                appController.cryoActivities.scanMinDuration)
            enabled: root.scanAllowed
        }

        CheckBox {
            id: scanCheckBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            // Greyed out and unticked below the minimum duration; the
            // controller unticks the record itself when the duration
            // drops, so the two agree.
            enabled: root.scanAllowed
            checked: root.scanRowsEnabled
            onToggled: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_scan_enabled(
                        root.instanceId, checked
                    )
                }
            }
        }

        // ---- Row 5: Beam ----

        ToolTippedLabel {
            text: "Beam"
            toolTipText: Strings.scanBeamLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        ComboBox {
            id: beamComboBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: root.width * 0.35
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            model: MicroscopeBounds.scanBeams
            textRole: "name"
            Binding on currentIndex {
                value: root._indexByKey(MicroscopeBounds.scanBeams, "id",
                                        root.scanBeam)
            }
            onActivated: {
                if (root.instanceId && currentIndex >= 0) {
                    appController.cryoActivities.set_gis_scan_beam(
                        root.instanceId,
                        MicroscopeBounds.scanBeams[currentIndex].id
                    )
                }
            }
        }

        // ---- Row 6: Ion species (FIB only) ----

        ToolTippedLabel {
            text: "Ion Species"
            toolTipText: Strings.scanIonSpeciesLabelTooltip
            enabled: root.scanRowsEnabled && !root.isSem
            visible: root.scanRowsShown
        }

        ComboBox {
            id: speciesComboBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: root.width * 0.35
            enabled: root.scanRowsEnabled && !root.isSem
            visible: root.scanRowsShown
            model: MicroscopeBounds.sputterIonSpecies
            textRole: "name"
            Binding on currentIndex { value: root.scanIonSpeciesIndex }
            onActivated: {
                if (!root.instanceId || currentIndex < 0) return
                appController.cryoActivities.set_gis_scan_ion_species_index(
                    root.instanceId, currentIndex
                )
                // The previous current belonged to the previous
                // species' list; take the new species' default.
                const species = MicroscopeBounds.sputterIonSpecies[currentIndex]
                appController.cryoActivities.set_gis_scan_fib_current_a(
                    root.instanceId,
                    species.beamCurrents[species.defaultCurrentIndex].value
                )
            }
        }

        // ---- Row 7: High voltage ----

        ToolTippedLabel {
            text: "High Voltage (kV)"
            toolTipText: Strings.scanHighVoltageLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        // SEM: a choice. FIB: fixed at 12 kV, shown read-only. The
        // layout skips whichever is invisible.
        ComboBox {
            id: semVoltageComboBox
            visible: root.scanRowsShown && root.isSem
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: root.width * 0.35
            enabled: root.scanRowsEnabled
            model: MicroscopeBounds.scanSemVoltages
            textRole: "display"
            Binding on currentIndex { value: root._semVoltageIndex }
            onActivated: {
                if (root.instanceId && currentIndex >= 0) {
                    appController.cryoActivities.set_gis_scan_sem_voltage_v(
                        root.instanceId,
                        MicroscopeBounds.scanSemVoltages[currentIndex].value
                    )
                }
            }
        }

        Label {
            id: fibVoltageLabel
            visible: root.scanRowsShown && !root.isSem
            text: MicroscopeBounds.scanFibHighVoltageKv
            font.pixelSize: AppConfig.pageBodyFontSize
            enabled: root.scanRowsEnabled
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredHeight: grid.controlRowHeight
            Layout.rightMargin: 12
            verticalAlignment: Text.AlignVCenter
        }

        // ---- Row 8: Beam current ----

        ToolTippedLabel {
            text: "Beam Current"
            toolTipText: Strings.scanBeamCurrentLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        ComboBox {
            id: currentComboBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: root.width * 0.35
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            model: root._currentList
            textRole: "display"
            Binding on currentIndex { value: root._currentIndex }
            onActivated: {
                if (!root.instanceId || currentIndex < 0) return
                const valueA = root._currentList[currentIndex].value
                if (root.isSem) {
                    appController.cryoActivities.set_gis_scan_sem_current_a(
                        root.instanceId, valueA
                    )
                } else {
                    appController.cryoActivities.set_gis_scan_fib_current_a(
                        root.instanceId, valueA
                    )
                }
            }
        }

        // ---- Row 9: Horizontal field width ----

        ToolTippedLabel {
            text: "HFW (µm)"
            toolTipText: Strings.scanHfwLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        CustomSpinBox {
            id: hfwSpinBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: grid.spinBoxWidth
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            from: MicroscopeBounds.scanHfwMinUm
            to: root._hfwMaxUm
            value: Math.round(root._hfwM * 1e6)
            // The C locale has no group separator: "1900", not "1,900".
            locale: Qt.locale("C")
            editable: true
            showArrows: true
            onValueModified: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_scan_hfw_m(
                        root.instanceId, root.scanBeam, value * 1e-6
                    )
                }
            }
        }

        // ---- Gap ----

        Item {
            Layout.columnSpan: 2
            Layout.preferredHeight: AppConfig.scanRowGroupGap
            visible: root.scanRowsShown
        }

        // ---- Row 10: Resolution ----

        ToolTippedLabel {
            text: "Resolution"
            toolTipText: Strings.scanResolutionLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        ComboBox {
            id: resolutionComboBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: root.width * 0.35
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            model: MicroscopeBounds.scanResolutions
            textRole: "display"
            Binding on currentIndex {
                value: root._indexByKey(MicroscopeBounds.scanResolutions,
                                        "value", root.scanResolution)
            }
            onActivated: {
                if (root.instanceId && currentIndex >= 0) {
                    appController.cryoActivities.set_gis_scan_resolution(
                        root.instanceId,
                        MicroscopeBounds.scanResolutions[currentIndex].value
                    )
                }
            }
        }

        // ---- Row 11: Dwell time ----

        ToolTippedLabel {
            text: "Dwell Time (µs)"
            toolTipText: Strings.scanDwellLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        CustomSpinBox {
            id: dwellSpinBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: grid.spinBoxWidth
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            decimals: 3
            floatFrom: MicroscopeBounds.scanDwellMinUs
            floatTo: MicroscopeBounds.scanDwellMaxUs
            floatValue: root.scanDwellS * 1e6
            floatStep: MicroscopeBounds.scanDwellMinUs
            editable: true
            showArrows: true
            onValueModified: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_scan_dwell_s(
                        root.instanceId, realValue * 1e-6
                    )
                }
            }
        }

        // ---- Row 12: Frame time (read-only) ----

        ToolTippedLabel {
            text: "Frame Time (s)"
            toolTipText: Strings.scanFrameTimeLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        Label {
            id: frameTimeLabel
            text: root._frameTimeS.toFixed(2)
            font.pixelSize: AppConfig.pageBodyFontSize
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredHeight: grid.controlRowHeight
            Layout.rightMargin: 12
            verticalAlignment: Text.AlignVCenter
        }

        // ---- Gap ----

        Item {
            Layout.columnSpan: 2
            Layout.preferredHeight: AppConfig.scanRowGroupGap
            visible: root.scanRowsShown
        }

        // ---- Row 13: Scan delay ----

        ToolTippedLabel {
            text: "Scan Delay (s)"
            toolTipText: Strings.scanDelayLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        CustomSpinBox {
            id: scanDelaySpinBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredWidth: grid.spinBoxWidth
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            from: appController.cryoActivities.scanDelayMin
            to: appController.cryoActivities.scan_delay_max(root.duration)
            value: root.scanDelayS
            editable: true
            showArrows: true
            onValueModified: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_scan_delay_s(
                        root.instanceId, value
                    )
                }
            }
        }

        // ---- Row 14: Scan time (read-only) ----

        ToolTippedLabel {
            text: "Scan Time (s)"
            toolTipText: Strings.scanTimeLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        Label {
            id: scanTimeLabel
            text: root._scanTimeS
            font.pixelSize: AppConfig.pageBodyFontSize
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            Layout.preferredHeight: grid.controlRowHeight
            Layout.rightMargin: 12
            verticalAlignment: Text.AlignVCenter
        }

        // ---- Row 15: Auto contrast and brightness ----

        ToolTippedLabel {
            text: "Run ACB"
            toolTipText: Strings.scanAcbLabelTooltip
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
        }

        CheckBox {
            id: scanAcbCheckBox
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
            enabled: root.scanRowsEnabled
            visible: root.scanRowsShown
            checked: root.scanAcb
            onToggled: {
                if (root.instanceId) {
                    appController.cryoActivities.set_gis_scan_acb(
                        root.instanceId, checked
                    )
                }
            }
        }
    }
}
