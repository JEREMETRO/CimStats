<p align="center">
  <img src="frontend/static/branding/cimstats/cimstats-256.png" alt="CimStats 标志" width="96">
</p>

# CimStats

CimStats 是 Cities in Motion 2 的存档分析与可视化工具，帮助你了解城市出行、评估公交运营，并检查线网与乘客出行方案。它支持单人和多人存档，将线路、公司与城市数据呈现在地图、图表和报表中，为调整线路与运营安排提供依据。

[![版本 0.3.2](https://img.shields.io/badge/版本-0.3.2-blue)](https://github.com/JEREMETRO/CimStats/releases/tag/v0.3.2)
[![平台 Windows](https://img.shields.io/badge/平台-Windows-0078D4)](#快速上手)
[![许可证 GPL-3.0-only](https://img.shields.io/badge/许可证-GPL--3.0--only-green)](LICENSE)

## 主要功能

### 最新信息

打开存档后，你可以先在最新信息页查看城市与运营概况，了解当前模拟日期、人口、客流及公共交通表现。页面结合当日趋势、亮点线路和关键变化提醒，帮助你找到值得进一步检查的线路与指标。

### 地图显示

地图页提供单线、线网和规划三个视图。你可以查看一条线路的走向、车站与方向指标，也可以按公司、制式、客流和运营时间等条件筛选整个线网，通过不同指标的染色观察服务分布与运营差异。

在规划视图中，你可以选择起终点、居民群体和出发时间，比较公交、步行与私家车方案，并查看公交方案的候车、乘车、换乘与步行过程。地图还支持查看建筑的服务线路，便于结合实际位置分析覆盖与接驳问题。

### 线路查询

线路查询页用于查找和比较存档中的线路。筛选公司与线路后，你可以查看客流、班次、首末班及只读时刻表，也可以进入地图检查线路的实际走向。线路与公司数据能够导出为工作簿，方便继续整理和分析。

### 统计数据

统计页从公司、网络和城市三个层面展示数据，分别用于了解经营状况、公交供给与客流，以及全市人口和出行变化。你可以选择时间范围和小时、日、周、月粒度，在支持的页面使用多公司对比或同期对比，观察不同公司的表现与同一指标在不同时期的变化。

图表支持切换展示方式、隐藏或恢复系列、查看悬停数值和放大浏览。缺失数据与真实零值分别显示，具体计算方式可以在指标口径文档中查阅。

### 导出与分享

你可以将查询结果导出为图表、工作簿或地图图片，也可以制作单条线路的成品线路图。线路图支持调整画幅、日夜风格、公司标志和信息字段，便于分享线路规划或记录城市运营成果。

## 快速上手

适用于 Windows 11 x64，可读取 Cities in Motion 2 v1.6.3 的 `.save` 存档。预编译版本无需安装 Python。

1. [下载正式版](https://github.com/JEREMETRO/CimStats/releases/latest)，运行 `CimStats_x64_v0.3.2.exe`。
2. 点击“打开存档”，或将 `.save` 文件拖入窗口，等待解析完成。
3. 从左侧选择最新信息、地图显示、线路查询或统计数据，按需设置筛选与时间范围。
4. 查看结果后，可以导出图表、地图或工作簿。

存档以只读方式解析。大型存档首次准备地图仍可能耗时较长；操作说明与常见问题见[用户指南](docs/USER_GUIDE.md)，版本变化见[变更记录](CHANGELOG.md)。

## 从源码运行

安装 Python 3.12，克隆仓库后在项目目录打开 PowerShell：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe CIM2_SaveStats.py
```

## 文档

- [文档索引与目录结构](docs/README.md)
- [产品需求](docs/requirements/product.md) · [图表需求](docs/requirements/charts.md) · [协作约定](AGENTS.md)
- [用户指南](docs/USER_GUIDE.md)
- [指标口径](docs/DATA_DEFINITIONS.md)
- [开发与测试](docs/DEVELOPMENT.md)
- [构建与发布](docs/RELEASE.md)
- [版本记录](CHANGELOG.md)
- [贡献指南](CONTRIBUTING.md) · [安全报告](SECURITY.md)

项目自有源码采用 [GNU GPL v3.0](LICENSE)。第三方组件保留各自许可，详见[第三方声明](THIRD_PARTY_NOTICES.md)和[项目声明](docs/PROJECT_NOTICE.md)。

CimStats 是 [JEREMETRO](https://github.com/JEREMETRO) 开发的非官方项目。同一作者还维护游戏修改器 [Cimod](https://github.com/JEREMETRO/Cimod)，用于调整 Cities in Motion 2 的出行机制与日常活动，并提供程序运行和画面显示方面的优化与修复。
