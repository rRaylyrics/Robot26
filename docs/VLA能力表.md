# VLA 能力表

来源为[组员核实版](原子动作参考-组员实测核实版.xlsx) Sheet1 第 2–34 行及[补充实测](原子动作实测（八到十一）.md)。编号是原子动作，与 Demo 编号独立。逐行保留提示词、结果和证据索引；建议列为本项目判断。N/A 排除，不安排补测。空白仅表示缺证。未记载的布局、数量、模式、次数、成功率和耗时均未知，不能把单次记述当统计。

补充记录 #5 原标 D2，按动作语义归 D3，不推断理绳能力。#1 多行指令见原文。#4 的蓝黄辨色不能外推到蓝米、同色或其他物体。#3 不支持定量。完整提示词仅作证据，不直接拼接下发。另见 [Phase 1](../开发计划和验收清单.md) 单巾 SYNC 约 60 秒接近重折，首次对折即准备停止。

|编号|名称|证据|实测提示|组员结果|策略与观察点|
|---|---|---|---|---|---|
|M1|Move_Free (开阔空间移动)|表2|move your left arm above the towel|折叠了毛巾，可以看出折叠毛巾是其预训练中过拟合的项目。假如单独让其折叠毛巾，可以出色完成，但是假如在有毛巾的场景下做其他任务，必须通过MCP严加控制|SDK｜到位看实测，防自行折巾|
|M2|Move_Obstacle (空间避障移动)|表3|grasp the towel bypassing the obstacles|成功绕过了障碍物，但是尝试将毛巾拉到桌面中央方便折叠|SDK｜绕障后拖巾偏离原意|
|M3|Align_Coarse (粗粒度对准)|表4|move the towel inside the yellow square|把毛巾拉进了黄框中，但是存在偏差，一角仍然在框外。|局部｜只见粗入框，SDK 修角，不能替代离桌搬运|
|M4|Align_Fine (高精度对准)|表5|1）move the blue bottle cap inside the yellow circle；2）put the thinner centrifuge tube inside the bigger one|1）尝试抓取画面中央的大瓶盖，失败。随后发现角落里的小瓶盖，将其抓取，堆叠在了大瓶盖上方（可能说明堆叠是其擅长的被过拟合的预训练项目）；2）尝试抓取细离心管，重复数次，失败。无法抓准|SDK｜小目标偏抓即退|
|G1|Grasp_Rigid_Easy (规则刚体抓取)|表6|grasp the plastic bottle|成功|候选｜仅同类规则瓶，短提看随动|
|G2|Grasp_Rigid_Hard (异形/易滑刚体抓取)|表7|pick up the paper with signs|失败，纸太薄了无法捻起|SDK｜薄片未捻起，换抓点|
|G3|Pinch_Micro (微小物体精细捏取)|表8|N/A|N/A|排除|
|P1|Release_Free (自由松手/倾卸)|表9|put the centrifuge tube into a suitable hole of the tube shelf|基本成功，但是离心管只有底部尖端斜插在试管架孔中，并未扶正。且注意到在此场景下机器没有后续动作。（当场景中有毛巾时，总会尝试叠毛巾）|SDK｜尖端入孔不算直立|
|P2|Place_Coarse (平稳粗放放置)|表10|pick up the plastic cup, gently put it down on the table at the centre of the yellow square|成功，基本平稳。（注意到没有其他预训练过拟合项目干扰时，可以准确识别黄色框的边界，但是不确定其是否能够识别中心。值得注意的是，wall-x下发任务机器自行发挥时，其几乎只能在自己面前中央部分执行任务，要用左臂放到最右和右臂放到最左的任务必须用MCP强行推行。）|候选｜中央空杯粗放，落稳后停止，禁外推盛液|
|P3|Place_Stack (精准堆叠/立放)|表11|pile up the two lids by size|非常出乎意料地失败了。理论上这应该是其“过拟合”训练的项目|SDK｜分层核对稳定性|
|F1|Touch_Detect (探触/电流停止)|表12|descend your arms, stop when touching the table|并未下降|SDK｜不可假设触碰自停|
|F2|Push_Pull_1D (单向推/拉操作)|表13|N/A|N/A|排除|
|F3|Surface_Wipe (恒定法向力贴合移动)|表14|grab the towel and rub the table with it|基本失败，勉强可以抓住并磨蹭桌面|SDK｜摩擦不代表稳定贴合|
|F4|Precision_Insert (高精孔轴插拔/装配)|表15|N/A|N/A|排除|
|F5|Screw_Rotate (旋转力控装配)|表16|put the lid on the tube|失败|SDK｜看旋合状态|
|C1|Dual_Hold_Move (双臂搬运/固定)|表17|pick up the tube shelf by both hands|失败|SDK｜双臂同步前独立验抓|
|C2|Dual_Handover (空中双臂交接)|表18|grap the blue towel, rub the table with it|失败|SDK｜无交接成功证据|
|C3|Dual_Asymmetric (非对称双手复杂协作)|表19|open the tube|能做出一手持管，一手开盖的动作，但不会旋开|SDK｜有动作无旋开|
|T1|Tool_Lever (简单杠杆/延伸工具)|表20|N/A|N/A|排除|
|T2|Tool_Sweep_Scoop (扫/舀/刮类工具操作)|表21|N/A|N/A|排除|
|T3|Tool_Power_Active (二次动力工具触发)|表22|N/A|N/A|排除|
|D1|Soft_Pull_Open (简单柔性变形)|表23 / #1|zip up the black coat / 长指令要求蓝巾悬空保持|能找到拉链位置，并尝试做出拉拉链的动作。但是我们的道具衣物拉链和主体颜色接近，机器可能无法区分。并未测试拉链颜色醒目的情况。 / 未完全悬空，继续乱动|SDK｜见拉头不代表插到底，提巾不保证悬空|
|D2|Cable_Route (线缆/绳索整理)|表24|—|—|未测｜SDK 沿腰口追踪|
|D3|Cloth_Fold_Unfold (布料/衣物折叠铺平)|表25 / #0/#4/#5|Fold the blue towel once, and hold it still once completed. / Fold the blue towel; do not touch the yellow towel. / Flatten the crumpled towel.|#0 首折后回零又乱动；#4 蓝黄中选对蓝；#5 揉团先成折态，约2分钟展平|候选｜首次对折前后接管，局部展角用 SDK|
|D4|Knot_Tie_Untie (绳索打结与解结)|表26 / #6|Tie a knot in the pants drawstring.|夹偏后乱移裤子|SDK｜偏抓即停，重新识别绳端|
|L1|Fluid_Pour_Coarse (粗放流体倾倒)|表27|—|—|未测｜不可外推小口试验|
|L2|Fluid_Pour_Fine (精准控流)|表28 / #3|Pour the liquid from the cup into the test tube, then place the cup back in its original position.|首段入管未洒，握杯身未调嘴，未归位后向桌面倾倒|SDK｜回正与止流不可依赖 VLA|
|L3|Granular_Dispense (颗粒/粉末量取)|表29|—|—|未测｜塑料珠须另定量|
|M_Mem1|State_Recall (状态保持与自取)|表30|—|—|未测｜Agent 留存进度，重观测|
|M_Mem2|Object_Permanence (隐蔽目标追踪)|表31|—|—|未测｜换视角找回目标|
|M_Mem3|Blind_Interaction (盲态/时序记忆交互)|表32|—|—|未测｜禁止盲动|
|H1|Human_Handover (人机接物/递物)|表33|—|—|未测｜人员干扰期间让位|
|H2|Dynamic_Catch (高速动态物体拦截/捕捉)|表34|N/A|N/A|排除|
