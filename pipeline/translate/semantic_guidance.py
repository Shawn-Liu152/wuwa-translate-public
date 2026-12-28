"""Bounded current-source reminders, never candidate translations or Gold."""
import re


VIEWER_EXPERIENCE = re.compile(r"\byou(?:\s+have|'ve|’ve)\s+(?:ever\s+)?seen\b", re.I)
JAPANESE_COUSIN = re.compile(r'いとこ|従兄弟|従姉妹')
JAPANESE_ADMISSION = re.compile(r'入れないで(?:ください)?')
KOREAN_DEMONSTRATIVE_RELATION = re.compile(r'(그분|저분|그\s*사람)의\s*(누나|언니|오빠|형|동생|친구)')
SPATIAL_BENEATH = re.compile(r'\bbeneath\b(?=\s*[,;:….—-]*$|\s+(?:the|a|an|this|that)\s+(?:table|bridge|floor|surface|stairs|window|balcony|bed|roof|water)\b)', re.I)
JAPANESE_LOCATION = re.compile(r'(?:廊下|通路|入口|部屋|広場|階段|庭|ロビー)に(?:は)?(?:まだ)?(?:います|いる|いました|いた)')
JAPANESE_UNFINISHED_FOCUS = re.compile(r'のは[、,，…\s]*$')
JA_SPEAKER_UNCERTAINTY = re.compile(
    r'(?:よく)?わか(?:らない|らん|りません|らなかった)(?![人方男女子やつ奴])'
    r'|(?:よく)?分か(?:らない|らん|りません|らなかった)(?![人方男女子やつ奴])'
    r'|知ら(?:ない|ん|なかった|ないけど|ないな|ないよ)(?![人方男女子やつ奴顔振ふ])'
    r'|知りません(?![人方])'
    r'|なんとも言え(?:ない|ん|ません)'
    r'|何とも言え(?:ない|ん|ません)'
    r'|はっきり(?:しない|わから|分か)'
    r'|見当(?:が|も)つかない'
)
KO_SPEAKER_UNCERTAINTY = re.compile(
    r'모르(?:겠(?:어|어요|네|네요|다|는데|지|음|습|고)?|겠다)'
    r'|잘\s*몰라(?:요)?(?![가-힣])'
    r'|확실하지\s*않(?:아|아요|다|네|네요|은데|은\s*것)?'
    r'|알\s*수\s*없(?:어|어요|다|네|네요|지)?'
    r'|장담(?:할\s*수|못)'
    r'|감(?:이|도)\s*안\s*(?:잡|와|오)'
)


def source_semantic_guidance(source, source_language='en', *, scope_layout='source-local-v2'):
    """Only lexical evidence in this ID triggers a reminder; at most four.

    Reminders describe what to preserve. They supply no completed Chinese
    sentence, character identity, or permission to repair an uncertain source.
    """
    source = str(source or '')
    notes = []

    def note(pattern, explanation, flags=0):
        match = re.search(pattern, source, flags) if isinstance(pattern, str) else pattern.search(source)
        if match:
            notes.append({'source_span': match.group(0), 'explanation': explanation})

    if source_language == 'en':
        if scope_layout == 'source-local-v3':
            note(SPATIAL_BENEATH, 'beneath的下方方向必须保留，不能只留下泛指位置的在；宾语未完时保留已知方向，不猜具体物体或地点')
        note(VIEWER_EXPERIENCE, '核对这个片段中you所指的人，保留见闻的主语；引语也不能擅改成说话人自己见过')
        note(r'\b(?:my|your|her|his|their|our|a|one|this|that|the)\s+(?:(?:older|younger)\s+)?sibling\b', '这里的sibling是单数中性亲属；保留一位手足，不把they/their擅改成多人；性别、长幼只据对应修饰', re.I)
        note(r'\b(?:sister|brother|cousin)\b', '亲属称谓的性别、长幼和堂表关系只采用当前原文明示的修饰；未说明的信息不要猜定', re.I)
        note(r'\btide\s+of\s+\w+\b', '按完整短语核对比喻或专名；普通潮流、潮汐不能仅因游戏背景改成黑潮', re.I)
        note(r'\b(?:about\s+to|going\s+to)\s+\w+\b', '保留即将发生的具体动作及其方向，不把克服、结束等动作改成迎来或开始', re.I)
        note(r'\b[A-Za-z]+\s+and\s+[A-Za-z]+\b', '核对并列成分及后面的动作，不能为简短省掉其中的含义', re.I)
        note(r'\b(?:as|for|because|with|of)\s*[,;:—-]*$', '当前原文末尾未完成；保留能确认的含义，不从猜测补出宾语、地点、名字或后半句', re.I)
        note(r"\b(?:I\s+(?:really\s+)?(?:don't|do\s+not)\s+know|dunno|I(?:'m|’m|\s+am)\s+not\s+sure|I\s+can(?:'t|’t|not)\s+tell)\b", '保留说话人明确的不确定或说不准语气，不要省略或改成肯定判断', re.I)
        note(r"\b(?:She|He)(?:'s|’s|\s+is)\s+(?:just\s+)?like\s+(?:me|you|us|him|her)\b", '保持人称代词主语（她/他）与类比方向，不要改成前句物品像自己', re.I)
        note(r'\bbuilt\s+into\b', '保留“嵌在/内置于…里”的嵌入空间关系，不要弱化成贴着或靠着', re.I)
        note(r'\bone\s+of\s+them\b', '承接前文所指群体类别（如“这类/其中之一”），无依据时不凭空替换对象', re.I)
    elif source_language == 'ja':
        if scope_layout == 'source-local-v3':
            note(JAPANESE_LOCATION, '这个片段只明示人在该处；不从いる补出站、坐、躺等姿态，姿态要有当前原文对应依据')
            note(JAPANESE_UNFINISHED_FOCUS, 'のは后的焦点尚未说完，可以承接时间、人物、条件等；不要擅定为原因、因为或为了，也不补后半句')
        note(JAPANESE_COUSIN, 'いとこ类称谓未必说明性别、长幼或堂表支系；证据不足使用中性的堂表亲，不指定表哥等身份')
        note(r'きょうだい|兄弟', '核对是否明确性别、长幼和人数；不因中文称呼习惯把中性亲属猜成弟弟、哥哥等')
        note(JAPANESE_ADMISSION, '入れないで是不要让人进入或不要放入；不能换成自己不要进入的入らないで，宾语省略也不得猜身份')
        note(r'濡れ(?:て|た|る)', '濡れる表达变湿；不能仅凭常识补成打滑、动不了或不想动')
        note(JA_SPEAKER_UNCERTAINTY, '保留说话人明确的不确定或搞不清语气，不要省略或改成肯定判断')
    elif source_language == 'ko':
        explanation = ('의将那位与其亲属或朋友区分为两个人；中文必须明示所属关系，不能把那位的朋友缩成那位朋友，后文再次出现那位仍指所属者'
            if scope_layout == 'source-local-v3' else '의明确标出对应那位的亲属或朋友；保留所属关系，不能把那位本人称为姐姐等')
        note(KOREAN_DEMONSTRATIVE_RELATION, explanation)
        note(r'(?<![가-힣])동생', '동생说明年幼手足，不单独说明性别；没有对应性别证据不要指定弟弟或妹妹')
        note(r'대신\s*$', '原文在代替关系处未完成；不猜替谁、做什么或添加人物')
        note(KO_SPEAKER_UNCERTAINTY, '保留说话人明确的不确定或说不准语气，不要省略或改成肯定判断')
    return notes[:4]
