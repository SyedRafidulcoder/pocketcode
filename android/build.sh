#!/bin/sh
# Ubuntu: apt install aapt apksigner zipalign dalvik-exchange android-sdk-platform-23 default-jdk-headless
set -e
cd "$(dirname "$0")"
JAR=${ANDROID_JAR:-/usr/lib/android-sdk/platforms/android-23/android.jar}
python3 -c "import json,glob;print('const CLOUD_FILES='+json.dumps({p[3:]:open(p).read() for p in glob.glob('../pocketcode/*.py')+glob.glob('../.devcontainer/*')}))" > assets/cloud.js
rm -rf build && mkdir -p build/classes
javac -nowarn -source 8 -target 8 -bootclasspath "$JAR" -d build/classes src/dev/pocketcode/app/Main.java
dalvik-exchange --dex --min-sdk-version=26 --output=build/classes.dex build/classes
aapt package -f -M AndroidManifest.xml -S res -A assets -I "$JAR" -F build/unsigned.apk
(cd build && aapt add unsigned.apk classes.dex >/dev/null)
zipalign -f 4 build/unsigned.apk build/aligned.apk
[ -f debug.keystore ] || keytool -genkeypair -keystore debug.keystore -storepass android -keypass android -alias d -keyalg RSA -validity 10000 -dname CN=PocketCode
apksigner sign --ks debug.keystore --ks-pass pass:android --out build/pocketcode.apk build/aligned.apk
apksigner verify build/pocketcode.apk
