"""Planning names from the CIM2 v1.6.3 Simplified Chinese game resources."""

from display_rules import compact_stop_name

# Only OBJECT_NAME entries reachable from the packaged building assets.
# BuildingData.GetName also tries parent IDs by dropping a hyphen suffix.
_ASSET_NAMES = {
    'apartment': '公寓楼',
    'art-gallery': '美术馆',
    'baseball-stadium': '棒球场',
    'basketball-field': '篮球场',
    'blast-furnace': '高炉',
    'blockhouse': '公寓楼',
    'brandenburg-gate': '勃兰登堡门',
    'buckingham-palace': '白金汉宫',
    'burj-al-arab': '迪拜帆船酒店',
    'bus-depot-01': '大型公共汽车车库',
    'bus-depot-02': '基础公共汽车车库',
    'cinema': '影院',
    'coal-conveyor': '运煤机',
    'coffeeshop': '咖啡厅',
    'cologne-dom': '科隆大教堂',
    'combustion-plant': '燃烧设施',
    'commercial': '商业建筑',
    'cooling-tower': '冷却塔',
    'cornerbuilding': '商业建筑',
    'corporate-building': '公司大楼',
    'department-store': '百货商店',
    'detached': '独立住宅',
    'diner': '餐馆',
    'distillation-column': '蒸馏塔',
    'europe-apartment': '公寓楼',
    'europe-blockhouse': '公寓楼',
    'europe-cathedral': '大教堂',
    'europe-church': '教堂',
    'europe-cityhouse': '公寓楼',
    'europe-detached': '独立式住宅',
    'europe-fastfood': '商业建筑',
    'europe-low-commercial': '商业建筑',
    'europe-medium-office': '办公楼',
    'europe-office': '办公楼',
    'europe-restaurant': '商业建筑',
    'europe-tenement': '廉租房',
    'europe-theatre': '剧院',
    'europe-townbuilding': '公寓楼',
    'fastfood': '商业建筑',
    'foodfactory': '工厂',
    'forge': '锻造车间',
    'fountain': '喷泉',
    'gas-bell': '气柜钟罩',
    'gas-plant': '煤气厂',
    'gas-tank': '煤气罐',
    'gherkin': '圣玛丽斧街30号',
    'grocery': '杂货店',
    'heavy-industry': '工厂',
    'highschool': '高中',
    'hospital': '医院',
    'hotel': '旅馆',
    'hypermarket': '大卖场',
    'library': '图书馆',
    'low-commercial': '商业建筑',
    'malmart': '百货商店',
    'med-factory': '工厂',
    'medium-factory': '工厂',
    'medium-tank': '汽油桶',
    'metro-depot-01': '基础地铁车库',
    'metro-depot-02': '大型地铁车库',
    'metro-depot-03': '基础地下地铁车库',
    'metro-depot-04': '大型地下地铁车库',
    'metro-station-entrance': '地铁站入口',
    'monorail-depot-01': '基础单轨车库',
    'monorail-depot-02': '大型单轨车库',
    'monorail-station-entrance': '单轨车站入口',
    'museum': '博物馆',
    'nightclub': '夜店',
    'nuclear-plant': '核电站',
    'office': '办公楼',
    'opera-house': '剧院',
    'parking-garage': '停车场',
    'pavillion': '亭子',
    'petrol-station': '加油站',
    'petronas-towers': '双子塔',
    'rathaus': '市政厅',
    'refinery': '冶炼厂',
    'rider-statue': '雕像',
    's-warehouse': '仓库',
    'school': '学校',
    'semidetached': '独立住宅',
    'shopping-center': '购物中心',
    'skyscraper': '大厦',
    'small-factory': '工厂',
    'small-tank': '汽油桶',
    'swimminghall': '游泳馆',
    'sydney-opera-house': '悉尼歌剧院',
    'tall-tanks': '汽油桶',
    'tenement': '廉租房',
    'theatre': '剧场',
    'toolfactory': '工厂',
    'tram-depot-01': '基础有轨电车车库',
    'tram-depot-02': '大型有轨电车车库',
    'trolley-depot-01': '基础无轨电车车库',
    'trolley-depot-02': '大型无轨电车车库',
    'villa': '别墅',
    'waterbus-depot-01': '水上巴士机库',
    'waterbus-entrance': '水上巴士站入口',
    'westminster-bigben': '伊丽莎白塔和威斯敏斯特宫',
}

_AREA_NAMES = {
    1: '重工业',
    2: '轻工业',
    3: '办公楼',
    4: '学校',
    5: '休闲购物',
    6: '高级休闲',
    7: '公园物件',
    8: '独立住宅',
    9: '郊区公寓',
    10: '别墅',
    11: '市中心建筑',
}

_VEHICLE_TYPES = {
    'bus': '公交',
    'metro': '地铁',
    'monorail': '单轨',
    'tram': '有轨电车',
    'trolley': '无轨电车',
    'waterbus': '水上巴士',
}

_BUILDING_FUNCTIONS = {
    'residential': '住宅',
    'work': '工作地点',
    'commercial': '商业建筑',
    'mixed': '混合用途建筑',
    'transport': '交通设施',
    'special': '特殊建筑',
}


def planning_building_name(building):
    if building is None:
        return ''
    name = (building.name or '').strip()
    if name:
        return name
    asset = building.asset_id or ''
    while asset:
        if asset in _ASSET_NAMES:
            return _ASSET_NAMES[asset]
        asset = asset.rpartition('-')[0]
    return _AREA_NAMES.get(building.game_area_type) or _BUILDING_FUNCTIONS.get(building.category, '建筑')


def planning_stop_name(custom, number, vehicle_type_ids):
    name = (custom or '').strip()
    if name or number is None or number <= 0:
        return name or None
    types = '/'.join(dict.fromkeys(_VEHICLE_TYPES[key] for key in vehicle_type_ids if key in _VEHICLE_TYPES))
    # The unmodified StopData.GetName uses GUI_STOP_PATTERN_TYPE.
    return compact_stop_name(f'{types} 车站 {number}') if types else f'车站{number}'
