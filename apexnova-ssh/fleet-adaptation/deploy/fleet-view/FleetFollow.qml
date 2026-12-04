import QtQuick 2.12
Rectangle {
  anchors.fill: parent
  implicitWidth: 570
  implicitHeight: 114
  FontLoader { id: cjk; source: "file:///home/sim/.cache/fleet-view/NotoSansCJK-Regular.ttc" }
  color: "#e818222e"
  radius: 10
  border.color: FleetFollow.accent
  border.width: 2
  Column {
    anchors.fill: parent
    anchors.margins: 18
    spacing: 6
    Text { text: FleetFollow.label; color: FleetFollow.accent; font.family: cjk.name; font.pixelSize: 30; font.bold: true }
    Text { text: "独立跟随视角  /  EXTERNAL FOLLOW"; color: "#e0e8f0"; font.family: cjk.name; font.pixelSize: 17 }
  }
}
