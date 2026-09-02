def merge_sort(arr):
    """
    归并排序算法实现
    参数:
        arr: 待排序的列表
    返回:
        排序后的新列表（不改变原列表）
    """
    if not isinstance(arr, list):
        raise TypeError(f"merge_sort 期望传入列表，但收到了 {type(arr).__name__}")
    
    if len(arr) <= 1:
        return arr
    
    try:
        # 分割数组
        mid = len(arr) // 2
        left = merge_sort(arr[:mid])
        right = merge_sort(arr[mid:])
        
        # 合并已排序的子数组
        return merge(left, right)
    except TypeError as e:
        # 捕获比较不同类型元素时引发的错误，提供更清晰的报错信息
        raise TypeError("数组中包含无法比较的元素类型") from e

def merge(left, right):
    """合并两个已排序的数组"""
    # 调试断言：确保传入的子数组确实是已排序的
    assert left == sorted(left), "merge 函数的 left 参数必须已排序"
    assert right == sorted(right), "merge 函数的 right 参数必须已排序"
    
    result = []
    i = j = 0
    
    while i < len(left) and j < len(right):
        # 使用 <= 保证排序的稳定性
        if left[i] <= right[j]:
            result.append(left[i])
            i += 1
        else:
            result.append(right[j])
            j += 1
    
    # 添加剩余元素
    result.extend(left[i:])
    result.extend(right[j:])
    return result

# 测试用例
if __name__ == "__main__":
    # 基本测试
    assert merge_sort([]) == []
    assert merge_sort([1]) == [1]
    assert merge_sort([3, 1, 2]) == [1, 2, 3]
    assert merge_sort([5, 3, 8, 6, 2, 7, 1, 4]) == [1, 2, 3, 4, 5, 6, 7, 8]
    
    # 重复元素测试
    assert merge_sort([4, 2, 4, 3, 2]) == [2, 2, 3, 4, 4]
    
    # 已排序数组测试
    assert merge_sort([1, 2, 3, 4]) == [1, 2, 3, 4]
    
    # 逆序数组测试
    assert merge_sort([9, 7, 5, 3, 1]) == [1, 3, 5, 7, 9]
    
    print("PASS")
