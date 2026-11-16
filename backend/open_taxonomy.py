"""Starting catalog and conservative open-set classification for the Web flow."""
import re
from v2 import taxonomy as legacy

VERSION='taxonomy-v2-open37'
CATEGORIES={
 '帽类':['棒球帽','渔夫帽','针织帽','贝雷帽','报童帽'],
 '眼镜类':['太阳镜','眼镜架'],
 '耳饰':['耳环','耳钉','耳夹'],
 '颈饰':['项链','吊坠'],
 '腕部配饰':['手链','手镯','手串','装饰腕带','手表'],
 '指饰':['戒指'],
 '腰部配饰':['腰带','裤链','腰链','专用腰挂布'],
 '袜类':['袜子'],
 '服装饰件':['胸针','徽章','袖章','肩章','袖扣','领针','领带夹'],
 '挂件及配件':['钥匙挂件','包挂','眼镜链'],
 '巾类':['方巾','三角巾','口袋巾','成型头巾'],
}
MAJOR_OF={s:m for m,items in CATEGORIES.items() for s in items}
ALIASES={
 '针织帽':['冷帽','毛线帽'],'太阳镜':['墨镜'],'眼镜架':['镜框','眼镜框'],
 '项链':['锁骨链','choker','毛衣链','古巴链','蛇骨链'],
 '戒指':['素圈','印章戒','开口戒'],'腰带':['皮带','铆钉腰带'],
 '袜子':['潮袜'],'钥匙挂件':['钥匙链','钥匙扣'],'手镯':['手环'],
 '装饰腕带':['腕带'],'专用腰挂布':['屁帘'],'方巾':['bandana','头巾'],
 '三角巾':['头巾','屁帘'],'成型头巾':['头巾','冷帽'],
}

def catalog_rows():
    return [{'id':s,'major':m} for m,items in CATEGORIES.items() for s in items]

def legacy_names(category):
    return list(dict.fromkeys([category,*ALIASES.get(category,[])]))

def canonical_names(old):
    return [s for s in MAJOR_OF if old in legacy_names(s)]

def explore_queries(majors):
    body={'帽类':'头部穿搭','眼镜类':'眼镜装饰','耳饰':'耳部饰品','颈饰':'颈部穿搭',
          '腕部配饰':'手腕装饰','指饰':'手指配饰','腰部配饰':'腰部穿搭','袜类':'袜子穿搭',
          '服装饰件':'服装装饰','挂件及配件':'个性挂件','巾类':'巾类穿搭'}
    return list(dict.fromkeys([f'男士 小众 {body.get(m,"穿搭配饰")}' for m in majors]+['男士 个性 穿搭配饰','街头 服装装饰 配件']))[:4]

def classify(title,hint=None):
    t=str(title or '').lower()
    reason=None
    decorative_wrist=bool(re.search(r'装饰护腕|皮革护腕|铆钉.*护腕|护腕.*铆钉',t))
    if re.search(r'香水|口罩(?:挂链|链|挂绳|绳)',t) or ('护腕' in t and (not decorative_wrist or re.search(r'运动|健身|支撑|加压|训练|护具',t))):
        reason='店主明确不选的范围'
    elif re.search(r'宠物|狗链|猫项圈|洗脸|毛巾|胡须罩|胡子罩|婴儿|宝宝|童款|儿童专用|手拿包|钱包|手包|笔袋|手提带',t):reason='非目标穿搭配饰'
    attrs={}
    for field,words in {'链型':['古巴','蛇骨'],'造型':['素圈','印章','十字架','几何'],
                        '结构':['开口','闭口'],'帽型':['短款','长款','护耳','堆堆'],
                        '图案':['佩斯利','腰果花','变形虫','几何','迷彩'],
                        '装饰':['铆钉','刺绣','流苏'],'用途':['头巾','围颈','腰挂']}.items():
        values=[w for w in words if w in t]
        if values:attrs[field]=values
    hits=[]
    def hit(category,pattern):
        if re.search(pattern,t):hits.append(category)
    hit('棒球帽',r'棒球帽|baseball')
    hit('渔夫帽',r'渔夫帽|bucket hat')
    hit('针织帽',r'冷帽|毛线帽|针织.{0,5}帽|beanie')
    hit('贝雷帽',r'贝雷帽|beret')
    hit('报童帽',r'报童帽|八角帽|前进帽|newsboy')
    hit('太阳镜',r'墨镜|太阳镜|sunglass')
    hit('眼镜架',r'眼镜架|眼镜框|镜框|镜架|eyeglass frame')
    hit('眼镜链',r'眼镜链|墨镜(?:挂)?链|glasses chain')
    if '眼镜链' in hits:hits=[x for x in hits if x not in ('太阳镜','眼镜架')]
    hit('耳钉',r'耳钉|ear stud')
    hit('耳夹',r'耳夹|耳骨夹|ear cuff')
    hit('耳环',r'耳环|earring')
    if '耳钉' in hits or '耳夹' in hits:hits=[x for x in hits if x!='耳环']
    necklace=bool(re.search(r'项链|古巴链|古巴项链|蛇骨链|蛇骨项链|锁骨链|毛衣链|长项链|choker|项圈|necklace',t))
    if necklace:hits.append('项链')
    if re.search(r'吊坠|pendant',t) and (not necklace or re.search(r'不含链|单独吊坠|仅吊坠',t)):
        hits=[x for x in hits if x!='项链'];hits.append('吊坠')
    hit('手表',r'手表|腕表|watch')
    hit('手链',r'手链|手绳|bracelet')
    hit('手镯',r'手镯|bangle')
    hit('手串',r'手串|佛珠|念珠')
    hit('装饰腕带',r'腕带|硅胶手环|织物手环|夜光手环')
    if decorative_wrist:hits.append('装饰腕带')
    if re.search(r'手环',t) and not any(x in hits for x in ('手链','手镯','手串','装饰腕带')):
        # A bare "手环" is structurally ambiguous.
        pass
    hit('戒指',r'戒指|指环|素圈|印章戒|开口戒|\bring\b')
    hit('腰带',r'腰带|皮带|\bbelt\b')
    hit('裤链',r'裤链|pants chain|wallet chain')
    hit('腰链',r'腰链')
    hit('钥匙挂件',r'钥匙链|钥匙扣|钥匙圈|keychain|key ring')
    if '裤链' in hits:hits=[x for x in hits if x!='钥匙挂件']
    hit('袜子',r'袜|\bsocks?\b')
    for category,pattern in [('胸针',r'胸针|brooch|lapel pin'),('徽章',r'徽章|badge'),
          ('袖章',r'袖章|臂章'),('肩章',r'肩章|epaulette'),('袖扣',r'袖扣|cufflink'),
          ('领针',r'领针'),('领带夹',r'领带夹|tie clip'),('包挂',r'包挂|bag charm')]:
        hit(category,pattern)
    if re.search(r'口袋巾|胸巾|西装.{0,4}方巾|pocket square|handkerchief',t):hits.append('口袋巾')
    elif re.search(r'海盗帽|成型头巾|护脸头套|巴拉克拉法|面罩一体',t):
        hits=[x for x in hits if x!='针织帽'];hits.append('成型头巾')
    elif re.search(r'三角巾|菱形巾',t):hits.append('三角巾')
    elif re.search(r'方巾|bandana',t):hits.append('方巾')
    elif re.search(r'屁帘|专用腰挂布',t):hits.append('专用腰挂布')
    hits=list(dict.fromkeys(hits))
    accessory_cue=bool(re.search(r'鞋带(?:装饰)?扣|鞋扣|领口.{0,8}(?:装饰|扣)|服装装饰|穿搭配饰|衣服装饰',t))
    if not reason and legacy.is_apparel(t) and not hits and not accessory_cue:
        reason='商品主体属于服装或鞋类'
    category=hits[0] if len(hits)==1 else '未归类'
    state='EXCLUDED' if reason else 'KNOWN' if len(hits)==1 else 'UNRESOLVED'
    return {'category':category,'major':MAJOR_OF.get(category,MAJOR_OF.get(hint,'待确认')),
            'classification_state':state,'classification_candidates':hits,'attributes':attrs,
            'classification_reason':reason or ('商品类型明确' if len(hits)==1 else '尚未确定商品类型，保留为待复核候选'),
            'taxonomy_version':VERSION}
