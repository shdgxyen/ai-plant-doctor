/**
 * Sentry2 + ESP32：串口拍照 → 存入 ESP32 闪存 → 手机浏览器查看/下载
 *
 * 原理：调用 Sentry 官方库 sentry.Snapshot(kSnapshot2Uart)，Sentry2 先回一帧指令应答，
 * 随后从同一个串口发出一张 JPEG，帧格式（小端，取自官方 ESP8285 图传例程）：
 *   | 0xF0 | 类型 1B (4=JPEG) | 宽 2B | 高 2B | 大小 4B | JPEG 数据 |
 *
 * 使用步骤：
 * 1. Arduino IDE 安装 Sentry 库：https://github.com/AITosee/Sentry-Arduino/releases
 *    开发板选 "ESP32 Dev Module"（默认分区即可，LittleFS 用的是其中的 SPIFFS 分区）
 * 2. 修改下面的 WiFi 名称/密码、串口引脚、波特率
 * 3. Sentry2 菜单里：输出端口设为 UART、标准协议（不是简单协议），
 *    UART 波特率与 SENTRY_BAUD 一致（推荐 921600，波特率越高拍照越快）
 * 4. 上传后打开串口监视器(115200)，记下打印出的 IP；
 *    手机连同一个 WiFi，浏览器打开 http://IP（iPhone 也可以用 http://sentry2.local）
 */
#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <LittleFS.h>
#include <Sentry.h>

// ---------------- 需要按自己情况修改 ----------------
const char *WIFI_SSID = "你的WiFi名称";
const char *WIFI_PASS = "你的WiFi密码";

#define SENTRY_RX_PIN 16      // ESP32 RX  ← Sentry2 TX
#define SENTRY_TX_PIN 17      // ESP32 TX  → Sentry2 RX
#define SENTRY_BAUD   921600  // 必须与 Sentry2 菜单里的 UART 波特率一致
// --------------------------------------------------

#define MAX_IMAGE_SIZE   (60 * 1024)  // 单张 JPEG 上限，画面越杂乱 JPEG 越大
#define MAX_PHOTOS       30           // 闪存里最多保留的照片数，超出自动删最旧的
#define IDLE_TIMEOUT_MS  500          // 串口超过这么久没有新数据就判定失败
#define PHOTO_DIR        "/p"
#define HOST_NAME        "sentry2"

Sentry2 sentry;
WebServer server(80);
HardwareSerial &SentrySerial = Serial2;

static uint8_t *image_buf = nullptr;
static uint32_t photo_seq = 0;   // 下一张照片的编号

// 读满 len 字节；串口空闲超过 IDLE_TIMEOUT_MS 返回 false
static bool readExact(uint8_t *dst, size_t len) {
  size_t got = 0;
  uint32_t last = millis();
  while (got < len) {
    int n = SentrySerial.available();
    if (n > 0) {
      got += SentrySerial.read(dst + got, min((size_t)n, len - got));
      last = millis();
    } else if (millis() - last > IDLE_TIMEOUT_MS) {
      return false;
    } else {
      delay(1);
    }
  }
  return true;
}

// 拍一张 JPEG 到 image_buf，返回字节数；失败返回 0，err 里写原因
static size_t capturePhoto(sentry_snapshot_src_e src, uint16_t *w, uint16_t *h, String &err) {
  while (SentrySerial.available()) SentrySerial.read();  // 清掉残留数据

  uint8_t ret = sentry.Snapshot(kSnapshot2Uart, src, kSnapshotTypeJPEG);
  if (ret != SENTRY_OK) {
    err = "Snapshot 指令失败, code=" + String(ret);
    return 0;
  }

  // 等图像帧头 0xF0
  uint32_t start = millis();
  while (SentrySerial.available() == 0 || SentrySerial.read() != 0xF0) {
    if (millis() - start > 1000) {
      err = "等待图像帧头超时（检查 Sentry2 固件版本和波特率）";
      return 0;
    }
    if (SentrySerial.available() == 0) delay(1);
  }

  uint8_t hdr[9];
  if (!readExact(hdr, sizeof(hdr))) {
    err = "读取图像头超时";
    return 0;
  }
  uint8_t type = hdr[0];
  *w = hdr[1] | (hdr[2] << 8);
  *h = hdr[3] | (hdr[4] << 8);
  uint32_t size = hdr[5] | (hdr[6] << 8) | ((uint32_t)hdr[7] << 16) | ((uint32_t)hdr[8] << 24);

  if (type != kSnapshotTypeJPEG || size < 4 || size > MAX_IMAGE_SIZE) {
    err = "图像头异常 type=" + String(type) + " size=" + String(size);
    delay(IDLE_TIMEOUT_MS);  // 等这一帧剩余数据发完再清掉
    while (SentrySerial.available()) SentrySerial.read();
    return 0;
  }
  if (!readExact(image_buf, size)) {
    err = "读取图像数据超时（可尝试降低波特率）";
    return 0;
  }
  if (image_buf[0] != 0xFF || image_buf[1] != 0xD8) {
    err = "数据不是 JPEG（可能丢字节，可尝试降低波特率）";
    return 0;
  }
  return size;
}

static sentry_snapshot_src_e srcFromArg() {
  return server.arg("src") == "screen" ? kSnapshotFromScreen : kSnapshotFromCamera;
}

static String photoPath(uint32_t seq) {
  char buf[24];
  snprintf(buf, sizeof(buf), PHOTO_DIR "/%06lu.jpg", (unsigned long)seq);
  return String(buf);
}

// 扫描已有照片：得到下一个编号，并删掉超出 MAX_PHOTOS 的旧照片
static void scanPhotos() {
  uint32_t min_seq = UINT32_MAX, max_seq = 0, count = 0;
  File dir = LittleFS.open(PHOTO_DIR);
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    uint32_t seq = strtoul(f.name(), nullptr, 10);
    min_seq = min(min_seq, seq);
    max_seq = max(max_seq, seq);
    count++;
  }
  photo_seq = count ? max_seq + 1 : 1;
  for (uint32_t s = min_seq; count > MAX_PHOTOS && s <= max_seq; s++) {
    if (LittleFS.remove(photoPath(s))) count--;
  }
}

// ---------------- 网页 ----------------
static const char INDEX_HTML[] PROGMEM = R"rawliteral(<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sentry2 相机</title>
<style>
body{margin:0;font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee}
main{max-width:640px;margin:auto;padding:12px}
h1{font-size:20px;margin:8px 0}
#view{width:100%;aspect-ratio:4/3;background:#222;border-radius:10px;object-fit:contain;display:block}
.row{display:flex;gap:8px;margin:10px 0;flex-wrap:wrap}
button,select{font-size:16px;padding:12px 14px;border-radius:10px;border:0;background:#333;color:#eee}
#shot{flex:1;background:#2e7dff;color:#fff;font-weight:600}
#live.on{background:#e5484d}
#status{font-size:14px;color:#aaa;min-height:20px}
#gallery{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
#gallery img{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:6px;background:#222}
</style></head><body><main>
<h1>Sentry2 相机</h1>
<img id="view" alt="">
<div class="row">
  <button id="shot">拍照</button>
  <button id="live">实时预览</button>
  <select id="src"><option value="camera">摄像头原图</option><option value="screen">屏幕画面(含识别框)</option></select>
</div>
<div id="status"></div>
<h1>已保存（点开后长按可存到手机相册）</h1>
<div id="gallery"></div>
</main><script>
const $=id=>document.getElementById(id), view=$('view'), status=$('status');
let live=false, busy=false;
function show(url){view.src=url}
async function loadList(){
  const names=await (await fetch('/list')).json();
  $('gallery').innerHTML=names.map(n=>`<a href="${n}" target="_blank"><img loading="lazy" src="${n}"></a>`).join('');
  if(!view.src&&names.length)show(names[0]);
}
$('shot').onclick=async()=>{
  if(busy)return; busy=true; status.textContent='拍照中…';
  const t=Date.now();
  try{
    const r=await (await fetch('/capture?src='+$('src').value)).json();
    if(!r.ok)throw new Error(r.err);
    show(r.name); status.textContent=`已保存 ${r.name}（${r.w}×${r.h}，${(r.size/1024).toFixed(1)} KB，${Date.now()-t} ms）`;
    loadList();
  }catch(e){status.textContent='失败：'+e.message}
  busy=false;
};
$('live').onclick=async()=>{
  live=!live; $('live').classList.toggle('on',live); $('live').textContent=live?'停止预览':'实时预览';
  let frames=0,t0=Date.now();
  while(live){
    if(busy){await new Promise(r=>setTimeout(r,100));continue}
    try{
      const res=await fetch('/live.jpg?src='+$('src').value);
      if(!res.ok)throw new Error(await res.text());
      const old=view.src; show(URL.createObjectURL(await res.blob()));
      if(old.startsWith('blob:'))URL.revokeObjectURL(old);
      frames++; status.textContent=`预览中 ${(frames*1000/(Date.now()-t0)).toFixed(1)} 帧/秒`;
    }catch(e){status.textContent='预览失败：'+e.message; await new Promise(r=>setTimeout(r,500))}
  }
};
loadList();
</script></body></html>)rawliteral";

static void handleCapture() {
  uint16_t w = 0, h = 0;
  String err;
  size_t size = capturePhoto(srcFromArg(), &w, &h, err);
  if (!size) {
    server.send(500, "application/json", "{\"ok\":false,\"err\":\"" + err + "\"}");
    return;
  }
  String path = photoPath(photo_seq);
  File f = LittleFS.open(path, "w");
  if (!f || f.write(image_buf, size) != size) {
    if (f) f.close();
    LittleFS.remove(path);
    server.send(500, "application/json", "{\"ok\":false,\"err\":\"写入闪存失败，空间不足？\"}");
    return;
  }
  f.close();
  photo_seq++;
  scanPhotos();
  Serial.printf("保存 %s  %ux%u  %u 字节\n", path.c_str(), w, h, (unsigned)size);
  server.send(200, "application/json",
              "{\"ok\":true,\"name\":\"" + path + "\",\"size\":" + size +
              ",\"w\":" + w + ",\"h\":" + h + "}");
}

static void handleLive() {
  uint16_t w = 0, h = 0;
  String err;
  size_t size = capturePhoto(srcFromArg(), &w, &h, err);
  if (!size) {
    server.send(500, "text/plain; charset=utf-8", err);
    return;
  }
  server.sendHeader("Cache-Control", "no-store");
  server.send_P(200, "image/jpeg", (const char *)image_buf, size);
}

static void handleList() {
  // 新照片在前；scanPhotos 保证留下的就是最近 MAX_PHOTOS 个编号
  String json = "[";
  bool first = true;
  for (uint32_t i = 1; i <= MAX_PHOTOS && i < photo_seq; i++) {
    String path = photoPath(photo_seq - i);
    if (!LittleFS.exists(path)) continue;
    if (!first) json += ",";
    first = false;
    json += "\"" + path + "\"";
  }
  json += "]";
  server.send(200, "application/json", json);
}

void setup() {
  Serial.begin(115200);
  delay(200);

  image_buf = (uint8_t *)malloc(MAX_IMAGE_SIZE);
  if (!image_buf) {
    Serial.println("内存不足");
    while (true) delay(1000);
  }

  if (!LittleFS.begin(true)) Serial.println("LittleFS 挂载失败");
  if (!LittleFS.exists(PHOTO_DIR)) LittleFS.mkdir(PHOTO_DIR);
  scanPhotos();

  SentrySerial.setRxBufferSize(8192);  // 必须在 begin 之前
  SentrySerial.begin(SENTRY_BAUD, SERIAL_8N1, SENTRY_RX_PIN, SENTRY_TX_PIN);
  Serial.println("等待 Sentry2 初始化...");
  // 第二个参数 false：不恢复 Sentry2 默认设置，保留你在菜单里的配置
  while (sentry.begin(&SentrySerial, false) != SENTRY_OK) {
    Serial.println("Sentry2 未响应，检查接线(TX/RX交叉)、UART模式和波特率");
    delay(1000);
  }
  Serial.println("Sentry2 已连接");

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // 关掉省电，网页响应更快
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("连接 WiFi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\n手机浏览器打开: http://%s\n", WiFi.localIP().toString().c_str());
  if (MDNS.begin(HOST_NAME)) Serial.println("或: http://" HOST_NAME ".local");

  server.on("/", [] { server.send_P(200, "text/html", INDEX_HTML); });
  server.on("/capture", handleCapture);
  server.on("/live.jpg", handleLive);
  server.on("/list", handleList);
  server.serveStatic(PHOTO_DIR, LittleFS, PHOTO_DIR, "max-age=86400");
  server.begin();
}

void loop() {
  server.handleClient();
}
