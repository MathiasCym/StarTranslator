# 第三方组件

星译官源码使用仓库已有的 BSD 2-Clause 许可。以下组件保留各自的许可证与版权声明。

- Electron / Chromium / Node.js：运行环境随安装包提供原有许可证。
- Python 3.11.9：来自 python.org 官方便携运行库，安装包保留运行库原有许可。
- Python 依赖：版本固定于 requirements-runtime.txt，运行库包含其发行元数据与许可证。
- 离线翻译：CTranslate2（MIT）和 SentencePiece（Apache 2.0）的许可证随 Python 依赖分发。英语与简体中文、繁体中文、日语及韩语之间的双语资源来自 Argos Translate，模型二进制按项目维护者声明适用 MIT / CC0，保留各包的原始说明。可选语言包从官方来源下载并校验摘要。见 [Argos 模型许可说明](https://github.com/argosopentech/argos-translate/issues/533) 和 [官方包索引](https://github.com/argosopentech/argospm-index)。
- 简繁中文离线转换：[OpenCC](https://github.com/BYVoid/OpenCC)（Apache 2.0），使用台湾正体及大陆简体词汇配置，随运行库分发许可证及词典。
- 日语、韩语离线直译包：[腾讯 Hy-MT2-1.8B](https://huggingface.co/tencent/Hy-MT2-1.8B)，采用 [Unsloth Q3_K_S 量化文件](https://huggingface.co/unsloth/Hy-MT2-1.8B-GGUF)（Apache 2.0）及 [llama.cpp b12864](https://github.com/ggml-org/llama.cpp/releases/tag/b12864)（MIT）。安装前校验模型与运行组件的 SHA-256 摘要。
- 韩语独立离线包：中韩互译使用 [简体中文→韩语](https://huggingface.co/shun89/opus-mt-zh-ko) 和 [韩语→简体中文](https://huggingface.co/shun89/opus-mt-ko-zh)（Apache 2.0）的 CTranslate2 INT8 转换，韩英互译使用 Argos 数据。独立包包含来源与许可证说明，实际试译范围见本机验收记录。
- 日语独立离线包：中日互译使用 [简体中文→日语](https://github.com/Helsinki-NLP/Tatoeba-Challenge/tree/master/models/zho-jpn)（CC BY 4.0）和 [日语→简体中文](https://huggingface.co/shun89/opus-mt-ja-zh)（Apache 2.0）的 CTranslate2 INT8 转换，日英互译使用 Argos 数据。独立包包含来源与许可证说明。
- pypdf：BSD 3-Clause；用于本地读取 PDF 文字层，不提供 OCR。许可证随固定版本的运行库元数据一并分发。
- pypdfium2 与 PDFium：通过本地 PDF 文字对象读写原版式译稿。Apache 2.0 / BSD 3-Clause 及 PDFium 所含组件的许可文件随运行库分发。
- OfficeCLI v1.0.155：Apache License 2.0；完整许可位于 vendor/officecli/LICENSE.txt，与组件一同分发。来源与二进制摘要见 backend/skills/sources.json。
- Humanizer：MIT License，Copyright (c) 2025 Siqi Chen；完整许可位于 backend/skills/LICENSE.humanizer.txt。
- rcedit：electron/rcedit 项目的构建工具，仅在开发和打包阶段使用；锁定现有已验证的工具摘要，不参与使用者的文档处理。

日语文体规则参考 [Humanizer JA Editor](https://github.com/Eonshore/humanizer-ja-editor) 的保真原则及 [日本翻译联盟的日语翻译样式指南](https://www.jtf.jp/tips/styleguide) 的文体统一规则。软件使用自行编写的提示。

参考文档中标明的其他项目用于设计和实现研究；其完整参考副本、使用者文档和研究诊断不上传到本仓库。
