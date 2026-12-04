#include "FleetFollow.hh"
#include <cmath>
#include <iostream>
#include <sstream>
#include <thread>
#include <QQuickWindow>
#include <QTimer>
#include <gz/gui/Application.hh>
#include <gz/gui/GuiEvents.hh>
#include <gz/gui/MainWindow.hh>
#include <gz/msgs/stringmsg.pb.h>
#include <gz/plugin/Register.hh>
#include <gz/rendering/RenderingIface.hh>
#include <gz/rendering/Scene.hh>

void FleetFollow::LoadConfig(const tinyxml2::XMLElement *xml)
{
  auto text = [xml](const char *key) {
    auto e = xml->FirstChildElement(key);
    if (!e || !e->GetText()) throw std::runtime_error(key);
    return std::string(e->GetText());
  };
  name = text("vehicle"); targetName = text("target");
  label = text("label"); accent = text("accent");
  std::istringstream(text("offset")) >> offset;
  fps = std::stoi(text("fps"));
  hfov = std::stod(text("hfov"));
  if (fps < 5 || fps > 30) throw std::runtime_error("FPS must be 5..30");
  followGain = std::stod(text("follow_gain"));
  trackGain = std::stod(text("track_gain"));
  status = node.Advertise<gz::msgs::StringMsg>("/fleet/view/" + name + "/status");
  auto main = gz::gui::App()->findChild<gz::gui::MainWindow *>();
  if (!main) throw std::runtime_error("Main window unavailable");
  main->installEventFilter(this);
  auto win = main->QuickWindow();
  main->SetShowDrawer(false);
  main->SetShowPluginMenu(false);
  const QString windowTitle = QString::fromStdString("Fleet View - " + name);
  int x, y, width, height;
  std::istringstream(text("geometry")) >> x >> y >> width >> height;
  QTimer::singleShot(2500, this, [win, windowTitle, x, y, width, height] {
    win->hide();
    win->setFlags(Qt::Window | Qt::FramelessWindowHint | Qt::BypassWindowManagerHint);
    win->setTitle(windowTitle);
    win->setGeometry(x, y, width, height);
    win->show();
    win->raise();
    QTimer::singleShot(200, win, [win, x, y] {
      win->setPosition(x, y);
      win->raise();
    });
  });
  emit ConfigChanged();
}

bool FleetFollow::eventFilter(QObject *object, QEvent *event)
{
  if (event->type() != gz::gui::events::PreRender::kType)
    return QObject::eventFilter(object, event);
  // Throttle only this GUI render thread. The server / SITLs keep their rates.
  auto now = std::chrono::steady_clock::now();
  if (nextFrame > now) std::this_thread::sleep_until(nextFrame);
  now = std::chrono::steady_clock::now();
  nextFrame = now + std::chrono::microseconds(1000000 / fps);
  auto scene = gz::rendering::sceneFromFirstRenderEngine();
  if (!scene) return false;
  if (!camera) {
    for (unsigned i = 0; i < scene->SensorCount(); ++i) {
      auto candidate = std::dynamic_pointer_cast<gz::rendering::Camera>(scene->SensorByIndex(i));
      if (candidate && candidate->HasUserData("user-camera")) { camera = candidate; break; }
    }
  }
  auto current = scene->VisualByName(targetName);
  if (!current) { target.reset(); return false; }
  if (!camera) return false;
  camera->SetHFOV(gz::math::Angle(hfov));
  if (current != target) {
    target = current;
    camera->SetHFOV(gz::math::Angle(hfov));
    camera->SetWorldPosition(target->WorldPosition() + offset);
    camera->SetFollowTarget(target, offset, true);
    camera->SetTrackTarget(target, {0, 0, .1}, true);
    camera->SetFollowPGain(followGain);
    camera->SetTrackPGain(trackGain);
    // Start facing the subject immediately; subsequent motion uses smooth gains.
    const auto direction = target->WorldPosition() - camera->WorldPosition();
    camera->SetWorldRotation(gz::math::Quaterniond(0,
      std::atan2(-direction.Z(), std::hypot(direction.X(), direction.Y())),
      std::atan2(direction.Y(), direction.X())));
    std::cout << "FleetFollow bound " << name << " to " << targetName << std::endl;
  }
  ++frames;
  if (lastStatus.time_since_epoch().count() == 0) lastStatus = now;
  const double elapsed = std::chrono::duration<double>(now-lastStatus).count();
  if (elapsed >= 1.0) {
    const auto cp = camera->WorldPosition(), tp = target->WorldPosition();
    std::ostringstream out;
    out << "{\"vehicle\":\"" << name << "\",\"target\":\"" << targetName
        << "\",\"render_fps\":" << frames/elapsed
        << ",\"hfov_rad\":" << camera->HFOV().Radian()
        << ",\"image_size\":[" << camera->ImageWidth() << ',' << camera->ImageHeight() << ']'
        << ",\"camera_m\":[" << cp.X() << ',' << cp.Y() << ',' << cp.Z()
        << "],\"target_m\":[" << tp.X() << ',' << tp.Y() << ',' << tp.Z()
        << "],\"follow_error_m\":" << (cp-tp-offset).Length() << '}';
    gz::msgs::StringMsg msg; msg.set_data(out.str()); status.Publish(msg);
    lastStatus = now; frames = 0;
  }
  return false;
}

GZ_ADD_PLUGIN(FleetFollow, gz::gui::Plugin)
