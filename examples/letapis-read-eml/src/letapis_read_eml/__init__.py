"""Mail messages (.eml): the subject, who wrote to whom, and the plain text."""

from email import message_from_bytes, policy

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder


def manifest():
    return ReaderManifest(
        name="eml", extensions=[".eml"], version=1, resource_class="light", build=build
    )


def build(*, max_file_bytes, model_url="", model_name=""):
    return EmlReader(max_file_bytes)


class EmlReader:
    def __init__(self, max_file_bytes):
        self.max_file_bytes = max_file_bytes

    def read(self, path, workdir):
        if path.stat().st_size > self.max_file_bytes:
            return Refusal(code="too_big")
        mail = message_from_bytes(path.read_bytes(), policy=policy.default)
        body = mail.get_body(preferencelist=("plain",))
        if body is None:
            return Refusal(code="no_text", message="the message has no plain text part")
        head = "\n".join(f"- {name}: {mail[name]}" for name in ("From", "To", "Date") if mail[name])
        return ResultFolder(markdown=f"# {mail['Subject'] or 'No subject'}\n\n{head}\n\n{body.get_content()}")
