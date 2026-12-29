"""测试默认关闭拟人等待：单测不因 human.pause 拖慢；需要时在用例内显式开启。"""
import os

os.environ.setdefault('ECOM_HUMAN_SCALE', '0')
