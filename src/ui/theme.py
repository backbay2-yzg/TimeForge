"""Clean minimalist desktop utility stylesheet for TimeForge."""

APP_QSS = """
QMainWindow, QDialog {
    background-color: #F8FAFC;
    color: #0F172A;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

QWidget {
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

QWidget#TransparentBox {
    background-color: transparent;
}

QLabel {
    color: #1E293B;
}

QToolTip {
    background-color: #0F172A;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 12px;
}

/* ---- Top Navigation Bar ---- */
QFrame#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}

QLabel#BrandTitle {
    font-size: 15px;
    font-weight: 700;
    color: #0F172A;
    padding-right: 4px;
}

QFrame#VDivider {
    background-color: #E2E8F0;
    max-width: 1px;
    min-width: 1px;
}

QFrame#HDivider {
    background-color: #E2E8F0;
    max-height: 1px;
    min-height: 1px;
}

QPushButton#TopTabBtn {
    text-align: center;
    padding: 6px 14px;
    border-radius: 6px;
    border: none;
    background-color: transparent;
    color: #475569;
    font-weight: 500;
    font-size: 13px;
}

QPushButton#TopTabBtn:hover {
    background-color: #F1F5F9;
    color: #0F172A;
}

QPushButton#TopTabBtn:checked {
    background-color: #EFF6FF;
    color: #2563EB;
    font-weight: 700;
}

/* ---- Edge-to-Edge Split Panes ---- */
QFrame#LeftPane {
    background-color: #FFFFFF;
}

QFrame#RightPane {
    background-color: #FAFBFC;
    border-left: 1px solid #E2E8F0;
}

QFrame#SubHeader {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}

QFrame#StatusFooter {
    background-color: #F8FAFC;
    border-top: 1px solid #E2E8F0;
}

QFrame#ActionFooter {
    background-color: #FFFFFF;
    border-top: 1px solid #E2E8F0;
}

QFrame#SourceStrip {
    background-color: #F8FAFC;
    border-bottom: 1px solid #E2E8F0;
}

/* ---- Typography & Badges ---- */
QLabel#SectionTitle {
    font-size: 13px;
    font-weight: 700;
    color: #0F172A;
}

QLabel#SubSectionTitle {
    font-size: 11px;
    font-weight: 700;
    color: #64748B;
}

QLabel#MutedLabel {
    color: #64748B;
    font-size: 12px;
}

QLabel#BadgeInfo {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 12px;
}

QLabel#BadgeWarn {
    background-color: #FEF3C7;
    color: #B45309;
    border: 1px solid #FDE68A;
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 12px;
}

QLabel#BadgeSuccess {
    background-color: #DCFCE7;
    color: #15803D;
    border: 1px solid #86EFAC;
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 12px;
}

QLabel#BadgeNeutral {
    background-color: #F1F5F9;
    color: #475569;
    border: 1px solid #E2E8F0;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 12px;
}

/* ---- Segmented Controls ---- */
QFrame#SegTrack {
    background-color: #F1F5F9;
    border: 1px solid #E2E8F0;
    border-radius: 7px;
}

QPushButton#SegBtn {
    background-color: transparent;
    color: #475569;
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 4px 4px;
    font-size: 12px;
    font-weight: 500;
}

QPushButton#SegBtn:hover {
    color: #0F172A;
}

QPushButton#SegBtn:checked {
    background-color: #FFFFFF;
    color: #2563EB;
    border: 1px solid #CBD5E1;
    font-weight: 700;
}

/* ---- Collapsible Accordion ---- */
QPushButton#CollapseToggle {
    background-color: #F1F5F9;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    padding: 0px;
    min-height: 30px;
}

QPushButton#CollapseToggle:hover {
    background-color: #E2E8F0;
}

QLabel#CollapseTitle {
    font-size: 12px;
    font-weight: 700;
    color: #334155;
    background: transparent;
}

QFrame#CollapseBody {
    background-color: transparent;
    border: none;
}

/* ---- Buttons ---- */
QPushButton {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 5px 11px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #F8FAFC;
    border-color: #94A3B8;
}

QPushButton:pressed {
    background-color: #F1F5F9;
}

QPushButton:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
}

QPushButton#PrimaryBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border: 1px solid #2563EB;
    font-weight: 600;
    padding: 7px 14px;
}

QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
    border-color: #1D4ED8;
}

QPushButton#PrimaryBtn:pressed {
    background-color: #1E40AF;
}

QPushButton#PrimaryBtn:disabled {
    background-color: #93C5FD;
    border-color: #93C5FD;
    color: #FFFFFF;
}

QPushButton#DangerBtn {
    background-color: #FFFFFF;
    color: #DC2626;
    border: 1px solid #FCA5A5;
}

QPushButton#DangerBtn:hover {
    background-color: #FEF2F2;
}

QPushButton#DangerBtn:disabled {
    background-color: #F8FAFC;
    color: #FCA5A5;
    border-color: #FECACA;
}

QPushButton#GhostBtn {
    background-color: transparent;
    color: #2563EB;
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 600;
}

QPushButton#GhostBtn:hover {
    background-color: #EFF6FF;
}

QPushButton#GhostBtn:disabled {
    color: #94A3B8;
    background-color: transparent;
}

QPushButton#ToolStatusReady {
    background-color: #DCFCE7;
    color: #15803D;
    border: 1px solid #86EFAC;
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 600;
}

QPushButton#ToolStatusReady:hover {
    background-color: #BBF7D0;
}

QPushButton#ToolStatusMuted {
    background-color: #F8FAFC;
    color: #64748B;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
}

QPushButton#ToolStatusMuted:hover {
    background-color: #F1F5F9;
    color: #0F172A;
}

/* ---- Inputs ---- */
QLineEdit, QSpinBox, QDateTimeEdit, QTimeEdit, QComboBox {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 4px 7px;
    min-height: 22px;
}

QLineEdit:focus, QSpinBox:focus, QDateTimeEdit:focus, QTimeEdit:focus, QComboBox:focus {
    border-color: #2563EB;
}

QLineEdit:disabled, QSpinBox:disabled, QDateTimeEdit:disabled, QTimeEdit:disabled, QComboBox:disabled {
    background-color: #F1F5F9;
    color: #94A3B8;
}

QCheckBox, QRadioButton {
    spacing: 6px;
}

QRadioButton::indicator {
    width: 14px;
    height: 14px;
    border-radius: 8px;
    border: 1.5px solid #94A3B8;
    background-color: #FFFFFF;
}

QRadioButton::indicator:hover {
    border-color: #2563EB;
}

QRadioButton::indicator:checked {
    width: 6px;
    height: 6px;
    border-radius: 8px;
    border: 5px solid #2563EB;
    background-color: #FFFFFF;
}

QCheckBox:disabled, QRadioButton:disabled {
    color: #94A3B8;
}

/* ---- Tables & Lists ---- */
QTableWidget, QListWidget {
    background-color: #FFFFFF;
    border: none;
    gridline-color: #F1F5F9;
    selection-background-color: #EFF6FF;
    selection-color: #0F172A;
    alternate-background-color: #FAFBFD;
    outline: none;
}

QTableWidget::item, QListWidget::item {
    padding: 3px 6px;
}

QHeaderView::section {
    background-color: #F8FAFC;
    color: #475569;
    font-weight: 600;
    font-size: 12px;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
    border-right: 1px solid #F1F5F9;
}

QProgressBar {
    background-color: #E2E8F0;
    border: none;
    border-radius: 3px;
    max-height: 6px;
    min-height: 6px;
}

QProgressBar::chunk {
    background-color: #2563EB;
    border-radius: 3px;
}

QScrollArea {
    border: none;
    background-color: transparent;
}

QScrollBar:vertical {
    background: transparent;
    width: 7px;
    margin: 2px 0;
}

QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 3px;
    min-height: 28px;
}

QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
    height: 0px;
}

QScrollBar:horizontal {
    background: transparent;
    height: 7px;
    margin: 0 2px;
}

QScrollBar::handle:horizontal {
    background: #CBD5E1;
    border-radius: 3px;
    min-width: 28px;
}

QScrollBar::handle:horizontal:hover {
    background: #94A3B8;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: transparent;
    width: 0px;
}
"""
