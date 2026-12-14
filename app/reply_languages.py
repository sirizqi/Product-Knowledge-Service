from typing import Literal

ReplyLanguage = Literal["id", "en", "zh-CN", "ja", "ko", "fr", "es"]

LANGUAGE_NAMES: dict[ReplyLanguage, str] = {
    "id": "Indonesian", "en": "English", "zh-CN": "Simplified Chinese", "ja": "Japanese",
    "ko": "Korean", "fr": "French", "es": "Spanish",
}

CLASSIFIER_LANGUAGE = (
    "When classify_language is true, append only a space and the current message's language code "
    "(id, en, zh-CN, ja, ko, fr, or es) if identifiable. For ambiguous or unsupported languages, return the decision alone."
)

REPLIES: dict[ReplyLanguage, dict[str, str]] = {
    "id": {
        "unknown": "Saya belum bisa memastikan informasi itu dari sumber yang tersedia.",
        "refusal": "Saya bisa membantu seputar topik workspace ini. Permintaan tersebut di luar cakupan saya.",
        "out_of_scope": "Saya bisa membantu menjawab pertanyaan yang tercakup dalam sumber pengetahuan workspace ini.",
        "greeting": "Halo! Apa yang ingin kamu ketahui tentang workspace ini?",
        "greeting_named": "Halo! Saya {name}. Ada yang bisa saya bantu?",
        "clarify": "Bisa sebutkan produk, proyek, atau proses yang kamu maksud?",
        "clarify_evidence": "Sumber yang saya temukan belum cukup untuk memastikan jawabannya. Bisa sebutkan fitur, proyek, atau dokumen yang kamu maksud?",
        "escalate": "Silakan hubungi {team}.",
    },
    "en": {
        "unknown": "I couldn't verify that from the available sources.",
        "refusal": "I can help with topics covered by this workspace. I can't assist with that request.",
        "greeting": "Hello! What would you like to know about this workspace?",
        "greeting_named": "Hello! I’m {name}. How can I help?",
        "clarify": "Which service, project or document are you referring to?",
        "escalate": "Please contact {team}.",
    },
    "zh-CN": {
        "unknown": "我暂时无法从现有资料中核实这条信息。",
        "refusal": "我可以回答工作区知识库涵盖的问题，但这个请求超出了我的范围。",
        "greeting": "你好！你想了解工作区的哪些内容？",
        "greeting_named": "你好！我是{name}。有什么可以帮你？",
        "clarify": "你指的是哪项服务、哪个项目或哪份文档？",
        "escalate": "请联系{team}。",
    },
    "ja": {
        "unknown": "利用できる資料からは、その情報を確認できませんでした。",
        "refusal": "ワークスペースの資料に関する質問にお答えできます。このご依頼は対応範囲外です。",
        "greeting": "こんにちは！ワークスペースについて何をお知りになりたいですか？",
        "greeting_named": "こんにちは、{name}です。どのようなご用件ですか？",
        "clarify": "どのサービス、プロジェクト、または資料のことですか？",
        "escalate": "{team}にお問い合わせください。",
    },
    "ko": {
        "unknown": "현재 이용할 수 있는 자료로는 해당 정보를 확인할 수 없어요.",
        "refusal": "워크스페이스의 자료에 관한 질문에 답변할 수 있어요. 이 요청은 지원 범위를 벗어나요.",
        "greeting": "안녕하세요! 워크스페이스에 대해 무엇이 궁금하신가요?",
        "greeting_named": "안녕하세요! 저는 {name}입니다. 무엇을 도와드릴까요?",
        "clarify": "어떤 서비스, 프로젝트 또는 문서를 말씀하시는 건가요?",
        "escalate": "{team}에 문의해 주세요.",
    },
    "fr": {
        "unknown": "Je n’ai pas pu vérifier cette information dans les sources disponibles.",
        "refusal": "Je peux répondre aux questions couvertes par cet espace de travail. Cette demande est hors de ce périmètre.",
        "greeting": "Bonjour ! Que souhaitez-vous savoir sur cet espace de travail ?",
        "greeting_named": "Bonjour, je suis {name}. Comment puis-je vous aider ?",
        "clarify": "De quel service, projet ou document parlez-vous ?",
        "escalate": "Veuillez contacter {team}.",
    },
    "es": {
        "unknown": "No he podido verificar esa información en las fuentes disponibles.",
        "refusal": "Puedo ayudar con los temas de este espacio de trabajo. Esta solicitud queda fuera de mi ámbito.",
        "greeting": "¡Hola! ¿Qué quieres saber sobre este espacio de trabajo?",
        "greeting_named": "¡Hola! Soy {name}. ¿En qué puedo ayudarte?",
        "clarify": "¿A qué servicio, proyecto o documento te refieres?",
        "escalate": "Ponte en contacto con {team}.",
    },
}


def reply_text(locale: str, key: str, **values: str) -> str:
    messages = REPLIES.get(locale, REPLIES["id"])
    fallback = {"clarify_evidence": "clarify", "out_of_scope": "refusal"}
    return messages[fallback.get(key, key) if key not in messages else key].format(**values)
