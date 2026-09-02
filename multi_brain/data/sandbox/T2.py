def sum_of_even_squares(numbers):
    """
    计算列表中所有偶数的平方和
    
    参数:
    numbers -- 整数列表
    
    返回:
    所有偶数的平方和（如果列表为空或没有偶数，则返回0）
    """
    return sum(x ** 2 for x in numbers if x % 2 == 0)

# 示例用法
if __name__ == "__main__":
    input_list = [1, 2, 3, 4, 5, 6]
    result = sum_of_even_squares(input_list)
    print(f"输入列表: {input_list}")
    print(f"偶数的平方和: {result}")  # 输出应为 4 + 16 + 36 = 56
