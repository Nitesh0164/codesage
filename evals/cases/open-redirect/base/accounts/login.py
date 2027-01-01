"""After the sign-in."""

from accounts.web import Redirect, Request


def after_login(request: Request) -> Redirect:
    return Redirect("/home")
