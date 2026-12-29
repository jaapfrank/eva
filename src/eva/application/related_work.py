"""Public adapters for owner-scoped task trees and bounded cancellation."""
from eva.application.task_runtime import engine


def related_work(work_id, *, load, children, render, missing):
    return engine().related_work(work_id, load=load, children=children, render=render, missing=missing)


def stop_related_work(work_id, *, inspect, stop, cancel_schedule=None):
    return engine().stop_related_work(work_id, inspect=inspect, stop=stop, cancel_schedule=cancel_schedule)
