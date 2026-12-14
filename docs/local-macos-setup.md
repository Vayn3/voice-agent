# 本机部署与编译技术课程验收

目录：`/Users/Shared/yjsgh/voice-agent`。
当前分支：`test2`，远端提交 `3f6c1fe0bf334410a6ba18c6f05ac44e263550ca`。
远端只有 `main`、`test`、`test2`，没有 `master`；本地已保留跟踪远端的 `main` 和 `test2`。

## 环境

Miniforge安装在 `/Users/a1/miniforge3`，环境名 `voiceTA`。
环境使用Python 3.11、Node.js 22和MySQL 8.4.2，适配Apple Silicon。
`requirements-web.txt`包含报告分析和浏览器语音所需依赖；原`requirements.txt`混有Windows Intel训练包，不适合原样安装到此Mac。
`environment.yml`可复现环境；本次已安装的完整包清单保存在父目录`.setup/conda-osx-arm64-lock.txt`和`.setup/pip-lock.txt`。

新终端可直接 `conda activate voiceTA`。如果当前VS Code终端还未加载Conda，先执行：

```sh
source /Users/a1/miniforge3/etc/profile.d/conda.sh
conda activate voiceTA
cd /Users/Shared/yjsgh/voice-agent
python scripts/run_dev.py --skip-install
```

该命令使用当前Python、自动启动本项目MySQL，再启动前后端。按Ctrl+C停止前后端；数据库仍保留并运行。
如端口已占用，先停止已有的本项目服务，不会自动杀掉占用端口的其他程序。
默认端口3000/8000是前端当前CORS支持的端口。

启动/停止本项目数据库：

```sh
python scripts/local_mysql.py
python scripts/local_mysql.py --stop
```

MySQL只监听 `127.0.0.1:3306`，数据库 `voiceTA`，本机演示连接账号 `root/root`。
数据目录 `data/mysql`，日志 `data/mysql.log`，均在Git忽略列表内。
数据库启动时自动建表、建立默认账号并同步Git中的课程种子，不导入旧SQL备份里的学生记录。

本机的 `3306` 已由另一项目占用。如果两套项目同时运行，可用 `3307` 启动课程智能体，继续使用原有 `data/mysql`：

```sh
VOICE_TA_DB_PORT=3307 \
VOICE_TA_DATABASE_URL='mysql+pymysql://root:root@127.0.0.1:3307/voiceTA?charset=utf8mb4' \
python scripts/run_dev.py --skip-install
```

## 页面和账号

- 登录：<http://localhost:3000/login>
- 学生端：<http://localhost:3000/student>，账号 `student/student123`
- 老师端：<http://localhost:3000/teacher>，账号 `teacher/teacher123`
- 配置页：<http://localhost:3000/config>，账号 `admin/admin123`
- 后端健康检查：<http://127.0.0.1:8000/api/health>
- API文档：<http://127.0.0.1:8000/docs>

课程码 `COMP2026`，任课教师胡雯蔷，当前按4个编译阶段自动识别项目进度。阶段三、四基准90/95，答辩最多10问，规则见[四阶段评价说明](compiler-four-stage-policy.md)。下文早期验收记录使用旧版实验分段评分，保留作历史证据。
默认学生已加入课程；老师可见该课程。课程种子重复同步不会重复创建课程。

用户提供的密钥已保存到 `data/config.json`，权限600并受Git忽略，不写入本文。
文档模型为 `qwen-long`。仓库默认代码模型 `qwen3-coder-plus`在当前账号返回404且不在可用模型清单；最终本机配置使用实测可调用的 `qwen3.7-plus`。首轮用 `qwen3-coder-flash` 验证协议链路，但其联合结论错误地把已审查源码称为缺失，因此增加完整源码联合证据并换用更强的模型复测。
实时语音使用火山API Key，模型版本 `1.2.1.1`。

## 示例报告与真实语音验收

报告：`output/pdf/compiler-lab1-sample-report.pdf`，五页可提取中文文本。
源码材料：`output/pdf/compiler-lab1-submission.zip`，含两种词法扫描器、构建测试、运行证据和范围说明。

学生端选择“实验1”，联合上传PDF和ZIP。该样例仅实现实验一，并明确说明未完成其他阶段；不能用作整门课程完成证明。PDF封面是演示格式，正式作业须使用教师提供的模板。

重新生成材料：

```sh
python examples/compiler-lab1/test_scanners.py
python scripts/generate_compiler_sample.py
```

现有测试与构建：

```sh
python -m unittest discover -s tests -v
python -m pip check
cd frontend
npm run build
```

真实模型/语音验收（调用计费API）：

```sh
python scripts/smoke_compiler_e2e.py --live --voice
```

该脚本登录默认账号、加入课程、上传报告与ZIP、等待6份材料联合分析，再用macOS Tingting合成16kHz单声道16位PCM回答，通过真实WebSocket获取ASR与24kHz助教音频，检查问答落库和必答覆盖后的总结评分。
模拟回答来自样例事实，不是真实学生成绩，也不代表人工麦克风设备验收。
验收记录在 `output/acceptance/compiler-e2e.json`，接收音频在同目录的 `received-assistant-voice.wav`。
如仅重测已有分析后的语音，可加 `--resume-session 会话ID`，避免重复文件分析。

当前一键启动日志：`logs/dev.log`，验收日志 `logs/compiler-e2e.log`；`logs/backend.log`、`logs/frontend.log`为首次分开启动的日志。
停止本次正在运行的一键服务（只停止其前后端）：

```sh
kill -TERM "$(cat /Users/Shared/yjsgh/voice-agent/logs/dev.pid)"
```

后端仅监测backend与ros_voice目录，上传Python源码不会触发开发服务重启。
所有新增部署和验收修改均保留为本地工作区更改，未提交或推送远端。

## 2026-10-14 最终验收结果

- 21项自动测试通过，包含材料完整性、课程种子、历史提交、评分、断线清理和非法问答ID检查。
- 前端生产构建通过，Python依赖检查通过。
- 五页PDF已逐页渲染检查；两种词法分析器共十次输出断言与一次手工溢出恢复断言通过。
- 真实qwen-long + qwen3.7-plus完成6份材料审查，联合核对9329字符完整源码/文本，引用具体文件行号。
- 最后一次语音验收完成6轮问答；本会话还保留此前8轮复测，共14条记录。返回约114.6秒24kHz助教语音。
- 6个必答问题覆盖有效，问答记录ID均可核对，最终总结和分项建议评分已保存，教师接口和学生页面均可读取。
- 最终记录：`output/acceptance/compiler-e2e.json`，状态`passed: true`。会话ID `77ba2b3cdd8a461c9ef50075ce94d216`。
- 页面截图：`output/acceptance/student-final.jpg`。该评分来自系统验收用的合成语音样例，不是学生成绩；人工麦克风与扬声器体验未作为本次验收项目。

复测时遇到的额外问题已修正：断线任务不退出、Python源码上传触发开发服务重启、模型误判已提供源码、模型拼错问答ID以及验收脚本结束后继续发送尾部静音。
无效问答ID会触发模型输出修复；未回答的问题仍阻止最终评分。

## 2026-10-16 提交失败排查

两次ZIP提交均已成功解压并保存5个文件，失败发生在调用DashScope模型时，不是文件接收阶段。
本机复测 `dashscope.aliyuncs.com` 的HTTPS连接在TLS握手时意外断开，Python报 `SSL: UNEXPECTED_EOF_WHILE_READING`，curl也复现SSL连接失败。
当时macOS系统HTTP/HTTPS代理为 `127.0.0.1:7897`，Clash的虚拟DNS将阿里云域名解析为 `198.18.0.18`；普通HTTPS网站仍可访问。需要检查Clash节点和阿里云域名的分流规则，恢复该API的连接后再重试。应用没有修改系统代理或关闭证书校验。

已补充修正：

- Uvicorn 0.30.3即使设置`--reload-dir`仍会监测当前目录，现额外以`--reload-exclude`排除data等运行目录。实际写入上传目录的Python文件后，后端worker PID保持不变。
- 页面错误现在明确区分“文件已接收，AI分析失败”、TLS握手失败、超时、鉴权失败和限流；日志保留完整异常以便定位。
- 本机验收脚本访问localhost时不再经过macOS系统HTTP代理。
- 24项测试通过。

本次仅重启后端以应用排除规则，当前后端PID记录为`logs/backend.pid`，日志为`logs/backend.log`；原有前端和数据库保持运行。
示例ZIP仅实现实验1。要复现原示例的分析范围，请选择“实验1”，并联合提交PDF与ZIP；选择“全部阶段”会额外评价尚未实现的阶段，但不会导致上述连接错误。

### 模型问题字段格式兼容

后续一次“全部阶段”提交已连接到模型，但模型将任务的`verification_questions`条目返回为带`id/question`的对象，而程序要求字符串，导致结构校验失败。
现对带明确非空`question`正文的对象提取正文，并保留原字符串条目；没有问题正文的对象仍拒绝，继续走模型输出修复。阶段覆盖、任务覆盖、证据和评分校验保持有效。
提示词同时明确区分任务内问题字符串数组与顶层`question_plan`问题对象数组。27项测试通过，包含7阶段混合问题格式、非法对象拒绝和覆盖/证据约束回归。

全阶段复测还发现模型会漏掉个别阶段的必答问题。后端现按教师任务与已验证的阶段评价补齐这些问题；证据不足阶段先询问完成范围，不编造已完成实现。补齐的问题仍必须实际回答，否则最终评分保持未完成。相关回归加入后共30项测试通过。

逐文件复测另发现模型可能返回缺少逗号的JSON。现为Qwen请求启用服务端`response_format={"type":"json_object"}`，并为当前Qwen3.7模型关闭思考模式；仍保留结构、证据和覆盖校验及有界修复。参见[阿里云结构化输出说明](https://help.aliyun.com/zh/model-studio/qwen-structured-output)。31项测试通过。

已使用原有文件重跑提交`6848fd83845a4e649a8dc9190893ef32`，无需重新上传：HTTP接口返回`completed`、`error=null`，6个文件已审查，覆盖7个阶段、17个任务，生成12道答辩问题。页面刷新后显示“报告已分析”，可进入问答界面。此结果代表材料分析完成，最终评分仍需完成必答问题。

### 本地语音播放与代理排查（2026-10-16）

网页运行链路已移除全部ROS导入、扬声器初始化、音频转发、打断与关闭逻辑。现在音频只经过火山语音WebSocket、后端转发和本机浏览器，不等待机器人播放。仓库原有`ros_voice`独立工具不参与网页运行，开发启动也不再监听该目录。

原浏览器播放器在主线程逐包立即启动音频，没有预缓冲；异常断开也未停止旧音频和麦克风，重连可能叠加播放。现使用AudioWorklet独立音频线程，默认240毫秒预缓冲、发生欠载后增加缓冲，支持清空旧回复和句尾播放完成后释放资源。麦克风连续重采样到16kHz、每20毫秒发送640字节PCM，并显式启用回声消除、降噪和自动增益。页面“音频连接状态”可查看实际缓冲耗尽次数；包间隔应结合每包音频时长判断，单独的较长包间隔不代表断音。

实际Clash控制器确认：`mode=rule`且`TUN=true`，`openspeech.bytedance.com`匹配`DOMAIN-SUFFIX,bytedance.com`，经“国内网站”组选择`DIRECT`。规则模式仍会接管并分流流量；TUN与系统代理是独立设置。应用直连同样可能经过TUN。排查期间未修改Clash规则、节点、TUN或系统代理。

旧`websockets==12.0`不自动读取系统代理；现更新为15.0.1，默认自动使用系统/环境代理。可通过应用环境变量`VOLC_REALTIME_PROXY=auto`、`direct`或明确的代理URL选择路径；`direct`只跳过应用显式代理，不绕过TUN。参见[官方代理说明](https://websockets.readthedocs.io/en/15.0.1/topics/proxies.html)。

实测当前网络：自动代理握手269毫秒、首段音频736毫秒；应用直连握手242毫秒、首段音频993毫秒，两条路径均成功。这一轮没有复现连接失败。原始语音流在浏览器重放10.62秒，每秒额外阻塞主线程100毫秒，记录0次播放缓冲耗尽；该测试不采集麦克风，不代表所有网络和设备条件下都无卡顿。证据保存在`output/diagnostics/`。33项后端测试、6项音频回归测试、TypeScript检查和生产构建通过。

不修改学生提交的实时连通性诊断：

```sh
python scripts/diagnose_voice.py --proxy auto
python scripts/diagnose_voice.py --proxy direct
cd frontend
npm test
```

诊断只朗读固定测试文字，结果存入`output/diagnostics/voice-auto.json`或`voice-direct.json`；添加`--save-audio`可保存这段合成语音。输出不包含密钥。

当前服务使用生产前端与不自动重载的后端，以避免开发编译影响语音测试。进程分别记录在`logs/frontend.pid`、`logs/backend.pid`，MySQL仍使用原项目数据。如修改前端，需重新`npm run build`并重启前端；日常开发仍可停止当前服务后用前文`run_dev.py`命令。

### 四阶段评价升级（2026-10-19）

已重新读取本次任务书并同步四阶段课程，提交入口不再选择实验/课设阶段。采用阶段基准与理解加减分，保留原要求和原成绩历史。网页语音由后端有限题单和一次追问状态控制，自动闲聊不转发给浏览器。

真实火山语音测试中，合成学生连续回答“这个我不太了解”，三个主问题各核实一次，共六问后正常结束，输出46.13秒音频，无连续教学或第二次追问；测试未写入学生记录。证据：`output/acceptance/compiler-four-stage-voice.json`。当前策略、默认阈值、评分公式与验证命令见`docs/compiler-four-stage-policy.md`。

本次最终验证为51项后端测试与6项音频回归测试全部通过，生产构建通过；真实文本模型完成源码与Word审查、四阶段分析和结构化评分。学生页面已确认四阶段、90/95基准、十问规则及无阶段选择的提交入口。迁移保留7次原提交、原问答及旧规则评分，未写入模拟答辩成绩。

### 多文件分析耗时优化（2026-10-19）

一次实际提交展开29个文件，其中25个可读文件、4个二进制产物。多份Flex/Bison生成代码使其拆为35次逐块模型审查，最后还需一次综合评价；原串行实现累计耗时超过17分钟，且无中间进度。

现将独立文件/代码块审查改为最多4路并行，所有文本和文档仍完整审查，汇总前按原文件/块顺序恢复，不跳过自动生成代码。综合评价仍等待全部审查成功；任一块失败不能用部分材料生成完整结论。页面显示已完成文件数、块数、最近完成文件、总耗时，以及综合评价阶段；历史正在运行的任务没有内部计数时只显示已知总文件数与耗时。日志记录每次模型调用耗时与审查完成计数，结果元数据记录审查耗时和总耗时。

53项后端测试和生产构建通过，新增测试验证四路实际同时开始、原文末尾保留、顺序稳定、进度计数，以及失败不生成部分评价。当前任务由旧进程继续完成，新服务接管网页请求，未重复提交或修改学生材料。旧进程PID暂存`logs/backend-draining.pid`，完成后台任务后自行退出；停止全部服务时若该进程仍存在，应先确认其确为本项目后端再停止。下一次提交使用并行流程，具体耗时仍取决于模型服务、文本长度、文件数量和校验重试。

### 分析完成后课程列表报错修复（2026-10-19）

上述实际ZIP分析已完成，25个可读文件、35个内容块全部审查，识别为阶段二基本实现。完整结果写入后，课程列表和课程统计接口触发MySQL `1038 Out of sort memory`：原查询对包含大JSON分析结果的完整报告记录执行排序，超过默认256KB排序缓冲区。健康检查与单条提交接口仍正常，学生页面却将列表接口失败统称“后端服务未连接”。

所有按时间查询报告的路径现先对ID进行排序，再按ID读取完整记录并恢复顺序，避免将源码审查JSON放入数据库排序。未调大数据库全局内存、未修改分析或评分。前端按接口返回显示HTTP错误，无法取得响应时显示“课程列表请求失败”，不再一律判定服务未启动；成功刷新时清除旧提示。

54项后端测试与生产构建通过。新增大JSON回归覆盖列表、统计、历史和最新提交，并断言排序查询仅选取ID。当前MySQL课程列表、课程详情、学生课程、报告列表、单条报告接口均返回200；重启前后分析结果SHA256一致，8次提交历史保留。网页已刷新确认恢复，旧后台工作进程完成后已退出。

### 已评分提交可再次语音问答（2026-10-19）

原学生页面只为尚未生成总结或答辩证据不足的提交显示问答入口，生成完整评分后入口被隐藏；后端没有禁止再次建立语音连接。现只要报告分析完成，始终提供入口，已生成总结时显示“再次进入语音问答”，并将操作按钮放在冗长的实验分析详情上方。问答页面对应显示“再次开始实时问答”。再次进入无需重复上传或分析；问答记录继续追加，重新生成总结时依据已有记录更新评分。

生产构建和6项音频回归通过。用当前已评分提交连续进行两次真实语音连接，两次均收到首题语音，分别10.38秒和10.22秒音频；验收替换数据库写入接口，未改动学生记录或成绩。证据：`output/acceptance/repeat-voice-connect.json`。

### 逻辑主问题与选择题回想提示（2026-10-19，题单版本3）

按教师最新要求替换此前的5主问/总十问规则。每个有实现或部分实现证据的阶段安排5个基础逻辑主问题，最后一个有证据的阶段再加1个AI/独立验证反思题。当前阶段一、二提交因此为11个主问题。问题关注作用、输入输出、先后关系、设计原因和简单测试，不要求定位函数名、行号或微观代码。

技术题通常准备2道不同角度的提示性选择题，AI验证题准备3道；不会、没听懂、想不起来或请求提示时依次提示，每次一题。主问题和提示分开计数，最多3次提示后换主问题；选择题可以说字母或“第一个/第二个”，可直接说“跳过”。新轮次按完整新题单开始，只对本轮实际回答评分；每条回答保存所属主问题、提示层数和选项结果。旧轮次记录、旧成绩及源码审查保留。题单升级后旧成绩折叠为历史参考，不重新分析ZIP。

60项后端测试、6项音频测试和生产构建通过；离线完整四阶段测试完成21个主问题及43道提示，不受旧十问截断。真实语音验收完成1个主问题、连续3道选择提示及结束，真实文本评分处理11个主问题和33条合成回答，能区分提示与独立回答；验收未写入学生记录或成绩。升级前后验证8次提交、37条原回答、原评分和文件审查内容不变。证据分别为`output/acceptance/compiler-guided-voice.json`、`compiler-guided-summary.json`和`guided-policy-preservation.json`，网页截图为`compiler-guided-policy-ui.jpg`。

可重复的只读真实服务验收：

```sh
python scripts/smoke_compiler_guided.py --live --mode voice
python scripts/smoke_compiler_guided.py --live --mode summary
```

验收会调用已配置的模型服务；语音使用系统合成回答，所有学生数据库写入均被替换为内存收集。具体提示证据和评分上限见`docs/compiler-four-stage-policy.md`。

### 基于实际回答的互动引导（2026-10-19，版本4）

上一版把较长的回答直接当作可以换题，延伸仅有预制选择题，造成“学生回答后只听到好的”的体验。现使用动态教学回复：每个主问题后根据学生刚说的话及该题最近几轮上下文继续2至3轮，先给具体反馈，再用小变化、反例、类比或线索追问；答对也可核对理解，答偏时温和指出混淆，不强制选择题，最多三轮后收束。每阶段5至6个主问题和本轮独立评分继续保留。

动态回复采用已配置的文本模型，只发送当前主题、短上下文和少量对应实现线索，不重复发送整包源码；实测三类短回复2.6至2.9秒。实时语音继续负责识别和播报，本地AudioWorklet播放保留。页面显示组织引导的状态，生成期间暂不发送新的麦克风帧；生成超时8秒时使用有内容的引导后备。

评分区分无答案提示的自主解释、获得线索后的回想及复述已教结论，不仅凭延伸轮次扣分。收束不能把老师说过的知识冒充学生已经理解，答非所问要说明仍需核对之处。原记录和成绩折叠为历史参考。

67项后端测试、6项音频测试和生产构建通过。真实语音验收中，合成学生先将词法分析误说为直接计算数值，助教澄清并用小例子追问，接着针对补充回答连续交流3轮，输出61.39秒音频后收束；全部回复来自模型，未使用固定选项后备。验收不写学生成绩。另复测答非所问的收束，模型明确保留未验证的知识点。证据：`output/acceptance/compiler-conversational-voice.json`、`adaptive-coach-cases.json`、`adaptive-coach-wrapup.json`。

升级前备份为`data/backups/compiler-before-conversational-v4-20261019T073900.json`。升级后8次提交、40条原回答、原成绩和文件审查内容均保持不变；课程列表和提交接口正常，当前两阶段题单仍为11个主问题。验证截图为`output/acceptance/compiler-conversational-ui.jpg`。

当前互动语音的只读验收命令：

```sh
python scripts/smoke_compiler_conversation.py --live
```
# 批量学生评价入口

启动后访问 `http://localhost:3000/evaluations`，可批量接收不同学生材料，保存分析并开展独立轮次语音问答。使用说明见 [batch-student-evaluations.md](batch-student-evaluations.md)。可选 Markdown 归档目录为 `data/student-evaluations/`，已加入 `.gitignore`。

### 实时语音提示词超限修复（2026-10-23）

报告答辩题单增加逐题报告依据后，旧实现仍将完整审查和完整题单发送为豆包 `system_role`，当前21题配置产生55,192字符的提示词。服务在学生回答后报告 `system=24814, total=24830 > 12288`，因此即使首题播报成功也会中断。

后端控制的答辩现在只向语音端发送313个UTF-8字节的识别/播报职责；题单、报告依据、动态教学规则及评分材料继续由后端和文本模型使用。连接前和会话初始化前均检查8,000字节预算，这是保守的字节限额，不是服务token数。兼容旧自由问答时仅发送公开题目和选项，剔除逐题报告上下文、评分答案和重复证据。服务返回上下文错误时显示可读提示、保留已回答记录并将轮次标为中断，不再发送正常完成事件。

110项后端测试通过，新增覆盖实际压缩协议包、完整大题单、发送前拦截以及中途错误后的记录与Markdown保存。真实服务验收保留当前完整21题题单，完成一次合成学生回答的语音识别、真实模型引导和两段播报，共45.59秒音频；未逐一回答21题，也未写入学生记录。重启后核对17次提交、34条问答和69个学生文件均未变化。证据位于 `output/acceptance/voice-prompt-budget-live.json` 和 `voice-prompt-budget-preservation.json`。

可重复的只读真实服务验收（使用已配置的模型服务，以系统合成语音代替麦克风）：

```sh
python scripts/smoke_voice_prompt_budget.py --live --session-id d176a11824de4c5e95b8cdf72e938fbc
```

修复后刷新评价页面并新建一轮独立问答即可，无需重新上传或分析作业。旧轮次和原成绩保留。
