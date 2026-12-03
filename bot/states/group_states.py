from aiogram.fsm.state import State, StatesGroup


class GroupStates(StatesGroup):
    awaiting_name = State()
    awaiting_announcement = State()  # data: group_id
    awaiting_comment = State()  # data: group_id, student_id, kind, submission_id
    awaiting_certificate = State()  # the IELTS result sent with a teacher request
    awaiting_reject_reason = State()  # an admin's; data: the request being refused (user_id, its message)


class AssignmentStates(StatesGroup):
    awaiting_prompt = State()  # data: group_id, module - the teacher's own question
