from src.heist_path.HeistPath import HeistPath


# 寻路到小吱
class HeistEntrancePath(HeistPath):
    def run_path(self):
        self.goto_heist_entrance()

    def goto_heist_entrance(self):
        self.log_round_info("正在寻路到小吱")
        self.sleep(0.50)
        self.switch_to_runner()
        self.sleep(0.20)
        self.send_key('s', down_time=0.73, after_sleep=0.20)
        self.send_key('a', down_time=0.10, after_sleep=0.10)
        self.send_key('a', down_time=0.10, after_sleep=0.10)
        self.send_key('a', down_time=2.40, after_sleep=0.20)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=5.20, after_sleep=0.20)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=2.50, after_sleep=0.20)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=9.80, after_sleep=0.20)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.click_relative(0.600, 0.001, key="middle", down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=12.86, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.click_relative(0.600, 0.001, key="middle", down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=9.32, after_sleep=0.20)
        self.send_key('d', down_time=2.80, after_sleep=0.20)
        self.send_key('w', down_time=1.60, after_sleep=0.20)
        self.send_key('d', down_time=1.00, after_sleep=0.20)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('w', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('d', down_time=0.10, after_sleep=0.10)
        self.send_key('s', down_time=0.38, after_sleep=0.20)
        self.send_key('a', down_time=1.28, after_sleep=0.20)
        self.send_key('w', down_time=0.72, after_sleep=0.20)
        self.log_round_info("完成寻路！")
        self.sleep(0.30)
        return True

    def run_from_bank(self):
        """Maa's Scheme 3 entrance route from the Pink Paw Bank teleport."""
        self.log_round_info("从粉爪总行传送点前往小吱")
        self.sleep(0.50)
        self.switch_to_runner(check_switched=True)
        self.sleep(0.20)
        # Match the original Maa entrance recovery: teleport preserves the camera.
        self.task.operate_click(0.5, 0.5, key="middle", down_time=0.08, after_sleep=0.20)
        steps = (
            ("w", 9.22, 0.20),
            ("d", 2.80, 0.20),
            ("w", 1.60, 0.20),
            ("d", 1.00, 0.20),
            ("w", 0.10, 0.10),
            ("w", 0.10, 0.10),
            ("d", 0.10, 0.10),
            ("d", 0.10, 0.10),
            ("s", 0.38, 0.20),
            ("a", 1.28, 0.20),
            ("w", 0.72, 0.20),
        )
        interaction = self.task.executor.interaction
        for key, duration, settle in steps:
            self.task.executor.check_enabled()
            interaction.send_key_down(key)
            try:
                self.task.sleep(duration)
            finally:
                interaction.send_key_up(key)
            self.task.sleep(settle)
