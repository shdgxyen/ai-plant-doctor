/**
 * 自动浇水下位机（Arduino Uno），由 Mixly「高配自动」改写，接线不变：
 *   A0 光敏   A1 土壤湿度   A2 水箱水位（雨水/水位传感器）   D4 DHT11
 *   D3 蜂鸣器（用 tone 驱动，有源 / 无源都能响）  D6 补光 LED（高电平亮）  D8 水泵（TC118S 输入）
 *   A4/A5 LCD1602（I2C 0x27）
 *
 * 和原程序的区别：
 *   - 只有"土壤偏干 且 水箱有水"才浇水；每次浇 DOSE_MS，浇完等 SOAK_MS 让水渗下去再判断
 *   - 任何情况下单次开泵不超过 MAX_PUMP_MS；水位不足立即停泵
 *   - 看门狗：程序卡死自动复位，复位后第一件事就是关泵
 *   - 缺水报警：刚缺水时响 3 声，之后每分钟响 1 声，可以静音
 *   - 自动浇水默认关闭，确认水泵方向后由树莓派打开（保存在 EEPROM）
 *   - 每 2 秒通过 USB 串口（9600）输出一行 JSON，并接受一行一条的命令：
 *       WATER <秒>   手动浇水（最多 MAX_PUMP_MS）
 *       STOP         立即停泵
 *       AUTO 0|1     关闭 / 开启自动浇水
 *       DRY <百分比> "土壤偏干"阈值，默认 22（≈原程序的读数 800）
 *       MUTE 0|1     取消静音 / 静音蜂鸣器（保存到 EEPROM）
 *       IP <地址>    树莓派的网址，显示在液晶屏第 3 屏（树莓派定时发送，Uno 重启后会重发）
 */
#include <Wire.h>
#include <EEPROM.h>
#include <avr/wdt.h>
#include <DHT.h>

#define PIN_LIGHT  A0
#define PIN_WATER  A2  // 实际接线和原 Mixly 程序相反：水位在 A2、土壤在 A1
#define PIN_SOIL   A1
#define PIN_DHT    4
#define PIN_BUZZER 3
#define PIN_LED    6
#define PIN_PUMP   8

// TC118S：D8 接 INA、INB 接地时高电平转；如果实测相反（INB 接了 VCC），把 HIGH 改成 LOW
#define PUMP_ON  HIGH
#define PUMP_OFF (PUMP_ON == HIGH ? LOW : HIGH)

#define LCD_ADDR      0x27
#define MAX_PUMP_MS   15000UL   // 单次开泵硬上限
#define DOSE_MS       5000UL    // 自动浇水每次时长
#define SOAK_MS       300000UL  // 浇完等 5 分钟再判断，防止传感器滞后导致浇过头
#define REPORT_MS     2000UL
#define WATER_LOW_CM  2.0       // 水箱低于这个深度不浇水并报警（与原程序一致）
#define WATER_OK_CM   2.3       // 回升到这个深度才解除缺水，避免在临界值来回跳
#define LIGHT_DARK    500       // 光敏读数不高于它就开补光灯（与原程序一致）
#define SOIL_UNPLUGGED 1015     // 读数接近满量程：传感器多半不在土里，不自动浇水
#define WATER_RAIL    1015      // 水位传感器泡满水也到不了这个读数，到了说明信号线接到了 5V
#define BEEP_HZ       2700      // 蜂鸣器频率；无源蜂鸣器必须靠这个频率才响得清楚
#define BEEP_MS       150
#define ALARM_REPEAT_MS 60000UL // 缺水期间每分钟提醒一次

DHT dht(PIN_DHT, DHT11);

struct Settings { uint8_t magic, autoOn, dryPct, muted; } cfg;
const uint8_t CFG_MAGIC = 0xA7;

int tempC = 0, humi = 0, soilRaw = 0, soilPct = 0, lightRaw = 0, waterRaw = 0;
float waterCm = 0;
bool dhtErr = true, tankLow = false;

bool pumpOn = false, soaking = false;
unsigned long pumpStartAt = 0, pumpMs = 0, soakStartAt = 0, lastReport = 0;

bool wasTankLow = false;
uint8_t beepsLeft = 0;
unsigned long nextBeepAt = 0, lastAlarmAt = 0;

bool lcdPresent = false;  // 上次检测时屏幕是否应答
char ipText[17] = "";     // 树莓派发来的 IP 地址，收到之前不显示第 3 屏

char cmdBuf[24];
uint8_t cmdLen = 0;

// ---------- 极简 LCD1602 I2C 驱动（PCF8574 背板：P0=RS P2=EN P3=背光 P4~P7=D4~D7）----------
static void lcdNibble(uint8_t nib, uint8_t rs) {
  uint8_t v = (nib << 4) | rs | 0x08;
  Wire.beginTransmission(LCD_ADDR);
  Wire.write(v | 0x04);  // EN 拉高
  Wire.write(v);         // EN 拉低，数据被锁存
  Wire.endTransmission();
  delayMicroseconds(50);
}
static void lcdSend(uint8_t b, uint8_t rs) {
  lcdNibble(b >> 4, rs);
  lcdNibble(b & 0x0F, rs);
}
static void lcdCmd(uint8_t c) {
  lcdSend(c, 0);
  if (c <= 3) delay(2);  // 清屏 / 归位比较慢
}
// 不管屏幕当前处于什么状态（比如带电插拔后错位了），这串指令都能把它拉回 4 位模式
static void lcdSync() {
  lcdNibble(0x03, 0); delay(5);
  lcdNibble(0x03, 0); delayMicroseconds(150);
  lcdNibble(0x03, 0);
  lcdNibble(0x02, 0);  // 切到 4 位模式
  lcdCmd(0x28);        // 2 行，5x8 点阵
  lcdCmd(0x0C);        // 显示开，无光标
  lcdCmd(0x06);
}
static void lcdInit() {
  delay(50);
  lcdSync();
  lcdCmd(0x01);
}
static void lcdLine(uint8_t row, const char *s) {
  lcdCmd(row ? 0xC0 : 0x80);
  for (uint8_t i = 0; i < 16; i++) lcdSend(*s ? *s++ : ' ', 1);
}

// ---------- 设置 ----------
static void loadSettings() {
  EEPROM.get(0, cfg);
  if (cfg.magic != CFG_MAGIC || cfg.dryPct < 5 || cfg.dryPct > 80) {
    cfg = {CFG_MAGIC, 0, 22, 0};
    EEPROM.put(0, cfg);
  } else if (cfg.muted > 1) {  // 旧版固件没有这个字段，EEPROM 里是 0xFF
    cfg.muted = 0;
    EEPROM.put(0, cfg);
  }
}

// ---------- 事件和上报 ----------
static void event(const char *name, const char *detail) {
  Serial.print(F("{\"event\":\""));
  Serial.print(name);
  Serial.print(F("\",\"detail\":\""));
  Serial.print(detail);
  Serial.println(F("\"}"));
}

static void report() {
  Serial.print(F("{\"t\":"));       Serial.print(tempC);
  Serial.print(F(",\"h\":"));       Serial.print(humi);
  Serial.print(F(",\"dht_err\":")); Serial.print(dhtErr);
  Serial.print(F(",\"soil\":"));    Serial.print(soilPct);
  Serial.print(F(",\"soil_raw\":"));Serial.print(soilRaw);
  Serial.print(F(",\"light\":"));   Serial.print(lightRaw);
  Serial.print(F(",\"water\":"));   Serial.print(waterCm, 1);
  Serial.print(F(",\"tank_low\":"));Serial.print(tankLow);
  Serial.print(F(",\"pump\":"));    Serial.print(pumpOn);
  Serial.print(F(",\"soaking\":")); Serial.print(soaking);
  Serial.print(F(",\"auto\":"));    Serial.print(cfg.autoOn);
  Serial.print(F(",\"dry\":"));     Serial.print(cfg.dryPct);
  Serial.print(F(",\"mute\":"));    Serial.print(cfg.muted);
  Serial.print(F(",\"lcd\":"));     Serial.print(lcdPresent);
  Serial.print(F(",\"up\":"));      Serial.print(millis() / 1000);
  Serial.println('}');
}

// ---------- 水泵 ----------
static void pumpStart(unsigned long ms, const char *reason) {
  if (tankLow) {
    event("refused", "tank_low");
    return;
  }
  if (ms > MAX_PUMP_MS) ms = MAX_PUMP_MS;
  digitalWrite(PIN_PUMP, PUMP_ON);
  pumpOn = true;
  pumpStartAt = millis();
  pumpMs = ms;
  event("pump_on", reason);
}

static void pumpStop(const char *why) {
  digitalWrite(PIN_PUMP, PUMP_OFF);
  if (!pumpOn) return;
  pumpOn = false;
  soaking = true;
  soakStartAt = millis();
  event("pump_off", why);
}

// ---------- 传感器 ----------
static void readWater() {
  waterRaw = analogRead(PIN_WATER);
  waterCm = waterRaw / 650.0 * 4;  // 原程序的换算
  if (waterCm < WATER_LOW_CM) tankLow = true;
  else if (waterCm >= WATER_OK_CM) tankLow = false;
}

static void readSensors() {
  readWater();
  soilRaw = analogRead(PIN_SOIL);
  soilPct = (int)((1 - soilRaw / 1023.0) * 100 + 0.5);  // 原程序的换算
  lightRaw = analogRead(PIN_LIGHT);
  float t = dht.readTemperature(), h = dht.readHumidity();
  dhtErr = isnan(t) || isnan(h);
  if (!dhtErr) {
    tempC = (int)(t + 0.5);
    humi = (int)(h + 0.5);
  }
}

// 读数贴着 0 或满量程不动，多半是信号线接到了 GND / 5V
static bool soilFault() { return soilRaw <= 5; }
static bool waterFault() { return waterRaw >= WATER_RAIL; }

// LCD 三屏轮流显示（每 4 秒翻一页），全部用完整英文单词，一看就懂：
//   第 1 屏  Temp:26C Hum:59%  /  Soil:70% Lt:284
//   第 2 屏  Tank:3.0cm OK      /  AutoWater: OFF
//   第 3 屏  Open on phone:     /  10.15.187.163（树莓派网址，收到 IP 后才显示）
static void showLcd() {
  static uint8_t refreshes = 0, page = 0;
  char l0[17], l1[17];
  // 先确认屏幕在 I2C 上应答；接线松了就跳过，重新接上时完整初始化一次（清掉残留乱码）
  Wire.beginTransmission(LCD_ADDR);
  bool ok = Wire.endTransmission() == 0;
  if (!ok) {
    lcdPresent = false;
    return;
  }
  if (!lcdPresent) {
    lcdPresent = true;
    lcdInit();
  }
  if (++refreshes % 2 == 0) {  // 每 2 次刷新（4 秒）翻页
    page = (page + 1) % 3;
    if (page == 2 && !ipText[0]) page = 0;
  }
  if (refreshes >= 15) {  // 每 30 秒重新同步一次，屏幕松动或带电插拔后能自己恢复
    refreshes = 0;
    lcdSync();
  }
  if (page == 0) {
    if (dhtErr) strcpy(l0, "Temp:ERR Hum:ERR");
    else snprintf(l0, sizeof(l0), "Temp:%dC Hum:%d%%", tempC, humi);
    if (soilFault()) snprintf(l1, sizeof(l1), "Soil:ERR Lt:%d", lightRaw);
    else snprintf(l1, sizeof(l1), "Soil:%d%% Lt:%d", soilPct, lightRaw);
  } else if (page == 2) {
    strcpy(l0, "Open on phone:");
    strcpy(l1, ipText);
  } else {
    if (pumpOn) {
      strcpy(l0, "Watering now...");
    } else if (waterFault()) {
      strcpy(l0, "Tank:ERR");
    } else {
      char w[6];
      dtostrf(waterCm, 3, 1, w);
      snprintf(l0, sizeof(l0), "Tank:%scm %s", w, tankLow ? "LOW!" : "OK");
    }
    snprintf(l1, sizeof(l1), "AutoWater: %s", cfg.autoOn ? "ON" : "OFF");
  }
  lcdLine(0, l0);
  lcdLine(1, l1);
}

// ---------- 缺水报警 ----------
static void updateAlarm(unsigned long now) {
  if (tankLow && !wasTankLow) {  // 刚缺水：连响 3 声
    beepsLeft = 3;
    nextBeepAt = lastAlarmAt = now;
  } else if (tankLow && now - lastAlarmAt >= ALARM_REPEAT_MS) {  // 之后每分钟 1 声
    beepsLeft = 1;
    nextBeepAt = lastAlarmAt = now;
  } else if (!tankLow) {
    beepsLeft = 0;
  }
  wasTankLow = tankLow;
  if (cfg.muted) beepsLeft = 0;
  if (beepsLeft && (long)(now - nextBeepAt) >= 0) {
    tone(PIN_BUZZER, BEEP_HZ, BEEP_MS);
    beepsLeft--;
    nextBeepAt = now + BEEP_MS * 2;
  }
}

// ---------- 命令 ----------
static void handleCommand(char *line) {
  if (!strncmp(line, "IP ", 3)) {  // 只更新显示，不回报，避免每 30 秒多一行数据
    strncpy(ipText, line + 3, sizeof(ipText) - 1);
    ipText[sizeof(ipText) - 1] = 0;
    return;
  }
  char *arg = strchr(line, ' ');
  long n = arg ? atol(arg + 1) : -1;
  if (!strncmp(line, "WATER", 5) && n > 0) {
    if (pumpOn) pumpStop("restart");
    pumpStart(n * 1000UL, "manual");
  } else if (!strcmp(line, "STOP")) {
    pumpStop("manual");
  } else if (!strncmp(line, "AUTO", 4) && (n == 0 || n == 1)) {
    cfg.autoOn = n;
    EEPROM.put(0, cfg);
  } else if (!strncmp(line, "DRY", 3) && n >= 5 && n <= 80) {
    cfg.dryPct = n;
    EEPROM.put(0, cfg);
  } else if (!strncmp(line, "MUTE", 4) && (n == 0 || n == 1)) {
    cfg.muted = n;
    EEPROM.put(0, cfg);
    if (n) noTone(PIN_BUZZER);
  } else {
    event("bad_command", line);
    return;
  }
  report();
}

static void readCommands() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      if (cmdLen) {
        cmdBuf[cmdLen] = 0;
        handleCommand(cmdBuf);
        cmdLen = 0;
      }
    } else if (cmdLen < sizeof(cmdBuf) - 1) {
      cmdBuf[cmdLen++] = c;
    }
  }
}

void setup() {
  // 最先关泵：看门狗复位后也从这里开始
  MCUSR = 0;
  wdt_disable();
  digitalWrite(PIN_PUMP, PUMP_OFF);
  pinMode(PIN_PUMP, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_BUZZER, LOW);
  digitalWrite(PIN_LED, LOW);

  Serial.begin(9600);
  Wire.begin();
  Wire.setWireTimeout(3000, true);  // 屏幕没接或接触不良时不至于卡死
  lcdInit();
  lcdLine(0, "AI Plant Doctor");
  lcdLine(1, "Starting...");
  dht.begin();
  loadSettings();
  delay(1000);
  event("boot", cfg.autoOn ? "auto_on" : "auto_off");
  wdt_enable(WDTO_4S);
}

void loop() {
  wdt_reset();
  unsigned long now = millis();
  readCommands();

  if (pumpOn) {
    readWater();
    if (tankLow) pumpStop("tank_low");
    else if (now - pumpStartAt >= pumpMs) pumpStop("done");
  }
  if (soaking && now - soakStartAt >= SOAK_MS) soaking = false;

  updateAlarm(now);

  if (now - lastReport >= REPORT_MS) {
    lastReport = now;
    readSensors();
    digitalWrite(PIN_LED, lightRaw <= LIGHT_DARK);
    // 土壤探头不在土里 / 接线错误、或水位读数可疑时都不自动浇水
    bool soilOk = soilRaw < SOIL_UNPLUGGED && !soilFault() && !waterFault();
    if (cfg.autoOn && !pumpOn && !soaking && soilOk && soilPct < cfg.dryPct) pumpStart(DOSE_MS, "auto");
    report();
    showLcd();
  }
}
