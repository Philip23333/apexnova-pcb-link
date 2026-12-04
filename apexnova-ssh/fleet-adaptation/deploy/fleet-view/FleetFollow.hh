#pragma once
#include <chrono>
#include <string>
#include <gz/gui/Plugin.hh>
#include <gz/math/Vector3.hh>
#include <gz/rendering/Camera.hh>
#include <gz/rendering/Visual.hh>
#include <gz/transport/Node.hh>

// Each GUI owns its rendering scene and follows only its configured model.
// No shared /gui/track command and no simulation / flight control commands.
class FleetFollow final : public gz::gui::Plugin
{
  Q_OBJECT
  Q_PROPERTY(QString label READ Label NOTIFY ConfigChanged)
  Q_PROPERTY(QString accent READ Accent NOTIFY ConfigChanged)
 public:
  QString Label() const { return QString::fromStdString(label); }
  QString Accent() const { return QString::fromStdString(accent); }
 signals:
  void ConfigChanged();
 protected:
  void LoadConfig(const tinyxml2::XMLElement *) override;
  bool eventFilter(QObject *, QEvent *) override;
 private:
  std::string name, targetName, label, accent;
  gz::math::Vector3d offset;
  double followGain = .15, trackGain = .15;
  double hfov = .663225;
  int fps = 20, frames = 0;
  gz::rendering::CameraPtr camera;
  gz::rendering::VisualPtr target;
  gz::transport::Node node;
  gz::transport::Node::Publisher status;
  std::chrono::steady_clock::time_point nextFrame{}, lastStatus{};
};
