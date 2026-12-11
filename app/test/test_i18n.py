"""Locale resource and prompt contract tests without external services."""
import unittest

from app.i18n import message
from app.i18n.prompts import localize_prose_messages


class LocaleTests(unittest.TestCase):
    def test_email_expiry_interpolation(self):
        self.assertEqual(message('email.reset.expiry', minutes=15), '驗證碼有效期限為 15 分鐘，請儘快使用。')

    def test_prose_instruction_preserves_history(self):
        original = [{'role': 'system', 'content': 'Original rules'}, {'role': 'user', 'content': '原始問題'}]
        result = localize_prose_messages(original, 'chat_start')
        self.assertEqual(original[0]['content'], 'Original rules')
        self.assertEqual(result[1], original[1])
        self.assertIn('繁體中文', result[0]['content'])

    def test_structured_analysis_is_unchanged(self):
        original = [{'role': 'system', 'content': 'JSON schema'}]
        self.assertIs(localize_prose_messages(original, 'chart_analysis'), original)

    def test_liuyao_fallback_gets_locale(self):
        result = localize_prose_messages([{'role': 'user', 'content': 'question'}], 'liuyao_chat_start_fallback')
        self.assertEqual(result[0]['role'], 'system')
        self.assertIn('世爻、應爻', result[0]['content'])


if __name__ == '__main__':
    unittest.main()
