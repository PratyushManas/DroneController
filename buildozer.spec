[app]

title = Drone Controller
package.name = dronecontroller
package.domain = org.pratyushmanas

source.dir = .
source.include_exts = py,png,jpg,jpeg,kv,atlas,json,txt

version = 1.0

requirements = python3,kivy

orientation = landscape

fullscreen = 1

android.api = 33
android.minapi = 24
android.ndk = 25b

android.permissions = INTERNET

android.archs = arm64-v8a, armeabi-v7a

log_level = 2

[buildozer]

warn_on_root = 1
