"""Extract native building door coordinates from the installed game assets."""
from pathlib import Path
import argparse,json,sys
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root/'src'))
from map_planning_prefabs import read_building_doors

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('bundles',type=Path)
    parser.add_argument('--output',type=Path,default=root/'data/planning-building-doors.json')
    args=parser.parse_args()
    data=read_building_doors(args.bundles)
    args.output.write_text(json.dumps(data,ensure_ascii=False,separators=(',',':')),encoding='utf8')
    print(f"Building entrance records: {len(data['positions'])}")
