"""Structural channel IDs. The live binding still establishes authority."""
from eva.application.task_runtime import engine


def is_whatsapp_conversation(value):
    return isinstance(value, str) and engine().whatsapp(value)


def private_return_route(turn, binding):
    return engine().return_route(turn.conversation_id, str(binding))


def private_text(turn):
    return engine().private_text(turn)
