# PLANT//SCAN 植物识别终端

树莓派 5 + USB 摄像头 + Uno 自动浇水装置：手机浏览器打开网页 → 拍照或上传 → Kimi（kimi-k3）结合环境数据识别植物、判断健康并给养护建议；同时显示土壤湿度、温湿度、光照、水箱水位。

## 手机怎么用
手机连和树莓派同一个 Wi-Fi，浏览器打开：
- `http://hannah.local`（iPhone 一般可用）
- `http://10.15.187.163`（安卓或 .local 打不开时用 IP；IP 可能随路由器变化，建议在路由器里给树莓派固定 IP）

- **省电**：摄像头平时休眠。点取景框才开预览，预览 60 秒后自动关；拍照不用先开预览，会自动唤醒（约 2 秒），拍完 10 秒没人用又休眠。
- 拍照后默认自动分析，约 20～60 秒出结果；照片、分析结果和拍照时的环境数据都存在树莓派 `~/plantcam/photos/`。
- 缺水时蜂鸣器先响 3 声、之后每分钟 1 声，网页上可一键静音（断电后仍保持）。
- 网页上有“水泵开关”：点一下开泵，最多 15 秒自动关（固件硬上限）；水箱缺水时开关变灰不能开。AUTO 按钮开关自动浇水。
- 水泵用继电器控制（IN 接 D8，高电平吸合），水泵电路用独立 5V 电源，经 COM / NO 接水泵，与 Uno、树莓派完全隔离。
- 液晶屏每 4 秒翻页：①温湿度、土壤湿度、光照 ②水箱水位、自动浇水开关 ③手机访问地址（树莓派每 30 秒把自己的 IP 发给 Uno，IP 变了会自动更新）。
- 安卓手机打不开 `hannah.local`（报 -105）时，直接用液晶屏第 3 屏上的 IP 地址访问。

## 文件
| 文件 | 作用 |
|---|---|
| app.py | 网页服务（Flask），端口 80 |
| camera.py | USB 摄像头，按需唤醒、空闲自动休眠 |
| kimi.py | 调用 Kimi 视觉模型，默认提问在这里改 |
| uno_link.py | 通过 USB 串口和 Uno 通信，记录传感器历史（`data/`） |
| static/index.html | 手机页面（赛博风格） |
| uno/plantcam_uno/ | Uno 固件源码（Arduino C++）；`uno/uno.sh` 在树莓派上备份 / 烧录 |
| uno/backup-*.hex | Uno 原来 Mixly 程序的固件备份，需要时可以烧回去 |
| .env（只在树莓派上） | API Key、模型、摄像头、省电等配置 |
| install.sh | 装依赖（清华 PyPI 镜像）+ 注册开机自启 |
| set-key.sh | 更换 Kimi API Key |

`.env` 里的 Key 和模型改完立即生效；摄像头和省电相关设置（`CAMERA_*`、`PREVIEW_SECONDS`）需要重启服务。

## 常用维护命令（在 Mac 终端执行）
```bash
ssh greenhouse@10.15.187.163 'kill $(systemctl show -p MainPID --value plantcam)'   # 重启服务（不用密码，systemd 会自动拉起）
ssh greenhouse@10.15.187.163 'journalctl -u plantcam -n 50'                          # 看最近日志
ssh -t greenhouse@10.15.187.163 ./plantcam/set-key.sh                                # 换 API Key
ssh greenhouse@10.15.187.163 'cd plantcam/uno && ./uno.sh flash plantcam_uno.hex'    # 烧录 Uno 固件
```
烧录时 `uno.sh` 会先建锁文件 `/tmp/plantcam-uno-flashing`，网页服务看到它就松开串口、不会去重连，烧完自动删锁、自动重连；任何时候烧录都不会和网页服务抢串口。
