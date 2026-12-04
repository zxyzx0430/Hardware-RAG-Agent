# PinProof Eval V2 · 第七轮接管与复核

## 真实结果
- Codex 原第七轮改动隔离快照：431 passed, 29 warnings, 428.26s，退出码 0。原始证据 E:/DevCaches/Temp/pinproof-v2-framework-iteration7-08tfad7w/framework.xml 与 framework.log。完整回归在接管新增代码之前开始，不代表最终新代码的全量回归。
- C02：新增 host-owned bus RPC，候选运行在固定 Python Docker，宿主独立维护寄存器、错误注入和调用证据。实际 Docker 运行原始缺陷、可信参考、伪造 bus.log、直接返回成功。定向回归 14 passed / 103.36s。
- C03：限制数字宏语法，拒绝重定义、续行、trigraph、八进制、注释拼接、异常字符、额外指令及重复 JSON 键。真实可信本机 C++ 预处理器回读实际宏值，检查与 wiring.json 一致；未执行任意候选 C/C++。定向 11 passed / 71.32s。
- C10：新增实际 Corpus 上传/索引及文档 ID 回读路径，使用仅存在于 KB 中的随机标记、原始句子、检索结果和来源事件，验证精确来源。统一 l3-live 路由已接入。合成引用/篡改反例 8 passed / 68.68s；真实 embedding 和模型调用未进行。
- 上述新增 33 项定向自检与原 431 项隔离回归不同批次，不能合并宣称最终全量通过。
- Docker engine /var/lib/docker 的 Windows backing VHD 已核实在 E:/DockerDesktopWSL/disk/docker_data.vhdx。E 盘检查时余 16.24GB，C 盘余 5.4GB。仅恢复此前暂停的 PinProof 专用工具链 bootstrap 容器，不触碰其他项目容器；最终目标镜像仍须实际生成并通过 smoke。

## 准入
L1 116 full；L2 31 full/39 partial；L3 2 full/10 partial；L4 18 partial。未因补充局部验收提升严格完成标记。剩余 67 项。独立 OS 隔离后端、独立 embedding/KB、每轮空记忆实例、完整目标编译镜像等仍未就绪。
仅建设评测框架；未执行正式模型跑分、未操作物理硬件，未修改产品业务实现、未提交推送。
