def launch_use_id(role):
    """Use the profile's own prompt mode for role-free adapter fixtures."""
    if role is None:
        return "task_manager"
    if role == "processor":
        return "processor.subscription"
    return role.value
