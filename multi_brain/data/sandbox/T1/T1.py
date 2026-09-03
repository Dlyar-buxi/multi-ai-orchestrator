def sum_of_squares_of_evens(nums):
    return sum(n ** 2 for n in nums if n % 2 == 0)

if __name__ == "__main__":
    numbers = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    result = sum_of_squares_of_evens(numbers)
    print(f"输入列表: {numbers}")
    print(f"偶数的平方和: {result}")
