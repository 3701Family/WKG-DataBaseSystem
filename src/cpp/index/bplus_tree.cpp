#include "index/bplus_tree.hpp"

#include <algorithm>
#include <cassert>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <memory>
#include <optional>
#include <utility>
#include <vector>

#include "core/errors.hpp"

namespace db_hotpath {
namespace detail {

struct BPlusTreeNode {
    bool leaf = false;
    std::vector<IndexEntry> entries;
    std::vector<std::unique_ptr<BPlusTreeNode>> children;
    BPlusTreeNode* next = nullptr;
};

}  // namespace detail

namespace {

using Node = detail::BPlusTreeNode;

constexpr std::size_t kLeafMax = 64;
constexpr std::size_t kLeafMin = 32;
constexpr std::size_t kInternalMax = 63;
constexpr std::size_t kInternalMin = 31;

struct EntryLess {
    const std::vector<TypeCode>* types = nullptr;

    bool operator()(const IndexEntry& lhs, const IndexEntry& rhs) const {
        const std::int64_t order =
            compare_keys(lhs.key, rhs.key, *types, true);
        if (order != 0) {
            return order < 0;
        }
        return lhs.rid < rhs.rid;
    }
};

int compare_entry(const IndexEntry& lhs, const IndexEntry& rhs,
                  const std::vector<TypeCode>& types) {
    const std::int64_t order = compare_keys(lhs.key, rhs.key, types, true);
    if (order != 0) {
        return static_cast<int>(order);
    }
    return lhs.rid == rhs.rid ? 0 : (lhs.rid < rhs.rid ? -1 : 1);
}

int compare_key_prefix(const Key& lhs, const Key& rhs,
                       const std::vector<TypeCode>& types,
                       std::size_t prefix_length) {
    for (std::size_t column = 0; column < prefix_length; ++column) {
        const bool lhs_null = is_null(lhs[column]);
        const bool rhs_null = is_null(rhs[column]);
        if (lhs_null || rhs_null) {
            if (lhs_null && rhs_null) {
                continue;
            }
            return lhs_null ? 1 : -1;
        }
        const std::int64_t order =
            compare_values(lhs[column], rhs[column], types[column]);
        if (order != 0) {
            return static_cast<int>(order);
        }
    }
    return 0;
}

std::unique_ptr<Node> make_leaf() {
    auto node = std::make_unique<Node>();
    node->leaf = true;
    node->entries.reserve(kLeafMax + 1);
    return node;
}

std::unique_ptr<Node> make_internal() {
    auto node = std::make_unique<Node>();
    node->leaf = false;
    node->entries.reserve(kInternalMax + 1);
    node->children.reserve(kInternalMax + 2);
    return node;
}

std::size_t child_index_for_entry(
    const Node& node, const IndexEntry& target,
    const std::vector<TypeCode>& types) {
    return static_cast<std::size_t>(
        std::upper_bound(node.entries.begin(), node.entries.end(), target,
                         EntryLess{&types}) -
        node.entries.begin());
}

std::size_t child_index_for_key_bound(
    const Node& node, const Key& key, const std::vector<TypeCode>& types,
    bool strict) {
    std::size_t low = 0;
    std::size_t high = node.entries.size();
    while (low < high) {
        const std::size_t middle = low + (high - low) / 2;
        const std::int64_t order =
            compare_keys(node.entries[middle].key, key, types, true);
        // For >= bound, separators equal to the key still send us left so
        // duplicate keys split across children are not skipped.  For a strict
        // > bound, equal separators send us right.
        const bool go_right = strict ? order <= 0 : order < 0;
        if (go_right) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }
    return low;
}

std::size_t child_index_for_prefix_bound(
    const Node& node, const Key& prefix, const std::vector<TypeCode>& types,
    bool strict) {
    std::size_t low = 0;
    std::size_t high = node.entries.size();
    while (low < high) {
        const std::size_t middle = low + (high - low) / 2;
        const std::int64_t order =
            compare_key_prefix(node.entries[middle].key, prefix, types,
                               prefix.size());
        const bool go_right = strict ? order <= 0 : order < 0;
        if (go_right) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }
    return low;
}

std::size_t leaf_position_for_entry(const Node& node,
                                    const IndexEntry& target,
                                    const std::vector<TypeCode>& types) {
    return static_cast<std::size_t>(
        std::lower_bound(node.entries.begin(), node.entries.end(), target,
                         EntryLess{&types}) -
        node.entries.begin());
}

std::size_t leaf_position_for_key_bound(
    const Node& node, const Key& key, const std::vector<TypeCode>& types,
    bool strict) {
    std::size_t low = 0;
    std::size_t high = node.entries.size();
    while (low < high) {
        const std::size_t middle = low + (high - low) / 2;
        const std::int64_t order =
            compare_keys(node.entries[middle].key, key, types, true);
        const bool go_right = strict ? order <= 0 : order < 0;
        if (go_right) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }
    return low;
}

std::size_t leaf_position_for_prefix_bound(
    const Node& node, const Key& prefix, const std::vector<TypeCode>& types,
    bool strict) {
    std::size_t low = 0;
    std::size_t high = node.entries.size();
    while (low < high) {
        const std::size_t middle = low + (high - low) / 2;
        const std::int64_t order =
            compare_key_prefix(node.entries[middle].key, prefix, types,
                               prefix.size());
        const bool go_right = strict ? order <= 0 : order < 0;
        if (go_right) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }
    return low;
}

struct Cursor {
    Node* leaf = nullptr;
    std::size_t position = 0;
};

Cursor leftmost_cursor(const Node& root) {
    Node* node = const_cast<Node*>(&root);
    while (!node->leaf) {
        node = node->children.front().get();
    }
    return Cursor{node, 0};
}

Cursor seek_key(const Node& root, const Key& key,
                const std::vector<TypeCode>& types, bool strict) {
    Node* node = const_cast<Node*>(&root);
    while (!node->leaf) {
        const std::size_t child =
            child_index_for_key_bound(*node, key, types, strict);
        node = node->children[child].get();
    }
    return Cursor{
        node, leaf_position_for_key_bound(*node, key, types, strict)};
}

Cursor seek_prefix(const Node& root, const Key& prefix,
                   const std::vector<TypeCode>& types, bool strict) {
    Node* node = const_cast<Node*>(&root);
    while (!node->leaf) {
        const std::size_t child =
            child_index_for_prefix_bound(*node, prefix, types, strict);
        node = node->children[child].get();
    }
    return Cursor{
        node, leaf_position_for_prefix_bound(*node, prefix, types, strict)};
}

Cursor seek_entry(const Node& root, const IndexEntry& target,
                  const std::vector<TypeCode>& types) {
    Node* node = const_cast<Node*>(&root);
    while (!node->leaf) {
        const std::size_t child =
            child_index_for_entry(*node, target, types);
        node = node->children[child].get();
    }
    return Cursor{node, leaf_position_for_entry(*node, target, types)};
}

struct InsertOutcome {
    bool inserted = false;
    bool split = false;
    IndexEntry promoted;
    std::unique_ptr<Node> right;
};

InsertOutcome insert_recursive(Node* node, IndexEntry entry,
                               const std::vector<TypeCode>& types) {
    if (node->leaf) {
        const EntryLess less{&types};
        const auto position = std::lower_bound(
            node->entries.begin(), node->entries.end(), entry, less);
        if (position != node->entries.end() &&
            compare_entry(*position, entry, types) == 0) {
            return {};
        }
        const std::size_t insert_position = static_cast<std::size_t>(
            position - node->entries.begin());
        if (node->entries.size() < kLeafMax) {
            node->entries.insert(position, std::move(entry));
            InsertOutcome outcome;
            outcome.inserted = true;
            return outcome;
        }

        // Preallocate the right node and the promoted separator before
        // touching the old leaf, keeping allocation failures non-destructive.
        auto right = make_leaf();
        const std::size_t middle = (kLeafMax + 1) / 2;  // 32 of 65
        IndexEntry promoted;
        if (insert_position < middle) {
            promoted = node->entries[middle - 1];
        } else if (insert_position > middle) {
            promoted = node->entries[middle];
        } else {
            promoted = entry;
        }
        node->entries.insert(position, std::move(entry));
        const auto split_begin = node->entries.begin() +
                                 static_cast<std::ptrdiff_t>(middle);
        std::move(split_begin, node->entries.end(),
                  std::back_inserter(right->entries));
        node->entries.erase(split_begin, node->entries.end());
        right->next = node->next;
        node->next = right.get();
        InsertOutcome outcome;
        outcome.inserted = true;
        outcome.split = true;
        outcome.promoted = std::move(promoted);
        outcome.right = std::move(right);
        return outcome;
    }

    const std::size_t child = child_index_for_entry(*node, entry, types);
    InsertOutcome outcome =
        insert_recursive(node->children[child].get(), std::move(entry), types);
    if (!outcome.inserted || !outcome.split) {
        return outcome;
    }

    const auto entry_position =
        node->entries.begin() + static_cast<std::ptrdiff_t>(child);
    node->entries.insert(entry_position, std::move(outcome.promoted));
    node->children.insert(
        node->children.begin() + static_cast<std::ptrdiff_t>(child + 1),
        std::move(outcome.right));
    outcome.promoted = IndexEntry{};
    outcome.split = false;
    if (node->entries.size() <= kInternalMax) {
        return outcome;
    }

    // Split an overfull internal node: the middle separator moves up.
    auto right = make_internal();
    const std::size_t middle = node->entries.size() / 2;
    IndexEntry promoted = node->entries[middle];
    const auto right_entries_begin =
        node->entries.begin() + static_cast<std::ptrdiff_t>(middle + 1);
    std::move(right_entries_begin, node->entries.end(),
              std::back_inserter(right->entries));
    const auto right_children_begin =
        node->children.begin() + static_cast<std::ptrdiff_t>(middle + 1);
    std::move(right_children_begin, node->children.end(),
              std::back_inserter(right->children));
    node->entries.erase(
        node->entries.begin() + static_cast<std::ptrdiff_t>(middle),
        node->entries.end());
    node->children.erase(
        node->children.begin() + static_cast<std::ptrdiff_t>(middle + 1),
        node->children.end());
    outcome.split = true;
    outcome.promoted = std::move(promoted);
    outcome.right = std::move(right);
    return outcome;
}

const IndexEntry& minimum_entry(const Node& node) {
    const Node* current = &node;
    while (!current->leaf) {
        current = current->children.front().get();
    }
    return current->entries.front();
}

std::size_t minimum_keys(const Node& node) {
    return node.leaf ? kLeafMin : kInternalMin;
}

void borrow_from_left(Node& left, Node& current, Node& parent,
                      std::size_t child_index) {
    if (current.leaf) {
        current.entries.insert(current.entries.begin(),
                               std::move(left.entries.back()));
        left.entries.pop_back();
        parent.entries[child_index - 1] = current.entries.front();
        return;
    }
    IndexEntry separator = std::move(parent.entries[child_index - 1]);
    IndexEntry new_separator = std::move(left.entries.back());
    left.entries.pop_back();
    auto borrowed_child = std::move(left.children.back());
    left.children.pop_back();
    current.children.insert(current.children.begin(),
                            std::move(borrowed_child));
    current.entries.insert(current.entries.begin(), std::move(separator));
    parent.entries[child_index - 1] = std::move(new_separator);
}

void borrow_from_right(Node& current, Node& right, Node& parent,
                       std::size_t child_index) {
    if (current.leaf) {
        current.entries.push_back(std::move(right.entries.front()));
        right.entries.erase(right.entries.begin());
        parent.entries[child_index] = right.entries.front();
        return;
    }
    IndexEntry separator = std::move(parent.entries[child_index]);
    IndexEntry new_separator = std::move(right.entries.front());
    right.entries.erase(right.entries.begin());
    auto borrowed_child = std::move(right.children.front());
    right.children.erase(right.children.begin());
    current.entries.push_back(std::move(separator));
    current.children.push_back(std::move(borrowed_child));
    parent.entries[child_index] = std::move(new_separator);
}

void merge_into_left(Node& left, Node& current, Node& parent,
                     std::size_t child_index) {
    if (current.leaf) {
        for (IndexEntry& entry : current.entries) {
            left.entries.push_back(std::move(entry));
        }
        left.next = current.next;
    } else {
        left.entries.push_back(std::move(parent.entries[child_index - 1]));
        for (IndexEntry& entry : current.entries) {
            left.entries.push_back(std::move(entry));
        }
        for (auto& child : current.children) {
            left.children.push_back(std::move(child));
        }
    }
    parent.entries.erase(
        parent.entries.begin() + static_cast<std::ptrdiff_t>(child_index - 1));
    parent.children.erase(
        parent.children.begin() + static_cast<std::ptrdiff_t>(child_index));
}

void merge_right_into_current(Node& current, Node& right, Node& parent,
                              std::size_t child_index) {
    if (current.leaf) {
        for (IndexEntry& entry : right.entries) {
            current.entries.push_back(std::move(entry));
        }
        current.next = right.next;
    } else {
        current.entries.push_back(std::move(parent.entries[child_index]));
        for (IndexEntry& entry : right.entries) {
            current.entries.push_back(std::move(entry));
        }
        for (auto& child : right.children) {
            current.children.push_back(std::move(child));
        }
    }
    parent.entries.erase(
        parent.entries.begin() + static_cast<std::ptrdiff_t>(child_index));
    parent.children.erase(
        parent.children.begin() + static_cast<std::ptrdiff_t>(child_index + 1));
}

#ifndef NDEBUG
void validate_subtree(const Node& node, const std::vector<TypeCode>& types,
                      bool is_root, int depth, int& leaf_depth,
                      std::vector<const Node*>& leaves) {
    if (node.leaf) {
        if (is_root) {
            if (node.entries.size() > kLeafMax) {
                fail("INTERNAL_ERROR", "B+ tree validation: root leaf too large");
            }
        } else if (node.entries.size() < kLeafMin ||
                   node.entries.size() > kLeafMax) {
            fail("INTERNAL_ERROR", "B+ tree validation: leaf occupancy");
        }
        if (!is_root && node.entries.empty()) {
            fail("INTERNAL_ERROR", "B+ tree validation: empty non-root leaf");
        }
        for (std::size_t i = 1; i < node.entries.size(); ++i) {
            if (compare_entry(node.entries[i - 1], node.entries[i], types) >= 0) {
                fail("INTERNAL_ERROR", "B+ tree validation: leaf ordering");
            }
        }
        if (leaf_depth == -1) {
            leaf_depth = depth;
        } else if (leaf_depth != depth) {
            fail("INTERNAL_ERROR", "B+ tree validation: leaf depth");
        }
        leaves.push_back(&node);
        return;
    }
    if (is_root) {
        if (node.entries.empty() || node.entries.size() > kInternalMax) {
            fail("INTERNAL_ERROR", "B+ tree validation: root occupancy");
        }
    } else if (node.entries.size() < kInternalMin ||
               node.entries.size() > kInternalMax) {
        fail("INTERNAL_ERROR", "B+ tree validation: internal occupancy");
    }
    if (node.children.size() != node.entries.size() + 1) {
        fail("INTERNAL_ERROR", "B+ tree validation: child count");
    }
    for (std::size_t i = 1; i < node.entries.size(); ++i) {
        if (compare_entry(node.entries[i - 1], node.entries[i], types) >= 0) {
            fail("INTERNAL_ERROR", "B+ tree validation: separator ordering");
        }
    }
    for (std::size_t i = 1; i < node.children.size(); ++i) {
        const Node& child = *node.children[i];
        if (child.entries.empty()) {
            fail("INTERNAL_ERROR", "B+ tree validation: empty child");
        }
        if (compare_entry(node.entries[i - 1], minimum_entry(child), types) != 0) {
            fail("INTERNAL_ERROR", "B+ tree validation: separator minimum");
        }
    }
    for (const auto& child : node.children) {
        if (!child) {
            fail("INTERNAL_ERROR", "B+ tree validation: null child");
        }
        validate_subtree(*child, types, false, depth + 1, leaf_depth, leaves);
    }
}

void validate_tree(const Node& root, const std::vector<TypeCode>& types) {
    int leaf_depth = -1;
    std::vector<const Node*> leaves;
    validate_subtree(root, types, true, 0, leaf_depth, leaves);
    for (std::size_t i = 0; i < leaves.size(); ++i) {
        const Node* expected_next = i + 1 < leaves.size() ? leaves[i + 1] : nullptr;
        if (leaves[i]->next != expected_next) {
            fail("INTERNAL_ERROR", "B+ tree validation: leaf links");
        }
    }
}
#endif

void rebalance_after_delete(std::unique_ptr<Node>& root_ptr, Node* current,
                            std::vector<Node*>& path,
                            std::vector<std::size_t>& child_indices,
                            const std::vector<TypeCode>& types) {
    (void)types;
    while (!path.empty()) {
        Node* parent = path.back();
        const std::size_t child_index = child_indices.back();
        if (parent == nullptr || child_index >= parent->children.size() ||
            parent->children[child_index].get() != current) {
            fail("INTERNAL_ERROR",
                 "B+ tree validation: rebalance path is inconsistent");
        }
        if (child_index > 0 && !current->entries.empty()) {
            parent->entries[child_index - 1] = minimum_entry(*current);
        }
        if (current->entries.size() >= minimum_keys(*current)) {
            // Only a change in the leftmost subtree can change a separator
            // one level higher.  Propagate that narrow case upward.
            if (child_index == 0) {
                path.pop_back();
                child_indices.pop_back();
                current = parent;
                continue;
            }
            return;
        }

        if (child_index > 0) {
            Node& left = *parent->children[child_index - 1];
            if (left.entries.size() > minimum_keys(left)) {
                borrow_from_left(left, *current, *parent, child_index);
                return;
            }
        }
        if (child_index + 1 < parent->children.size()) {
            Node& right = *parent->children[child_index + 1];
            if (right.entries.size() > minimum_keys(right)) {
                borrow_from_right(*current, right, *parent, child_index);
                if (child_index == 0) {
                    path.pop_back();
                    child_indices.pop_back();
                    current = parent;
                    continue;
                }
                return;
            }
        }

        if (child_index > 0) {
            Node& left = *parent->children[child_index - 1];
            merge_into_left(left, *current, *parent, child_index);
        } else {
            Node& right = *parent->children[child_index + 1];
            merge_right_into_current(*current, right, *parent, child_index);
        }
        path.pop_back();
        child_indices.pop_back();
        current = parent;
    }
    while (!root_ptr->leaf && root_ptr->entries.empty()) {
        std::unique_ptr<Node> new_root =
            std::move(root_ptr->children.front());
        root_ptr = std::move(new_root);
    }
#ifndef NDEBUG
    validate_tree(*root_ptr, types);
#endif
}

}  // namespace

BPlusTree::BPlusTree(std::vector<TypeCode> key_types)
    : root_(make_leaf()), key_types_(std::move(key_types)) {}

BPlusTree::~BPlusTree() = default;

BPlusTree::BPlusTree(BPlusTree&& other) noexcept = default;

BPlusTree& BPlusTree::operator=(BPlusTree&& other) noexcept = default;

std::size_t BPlusTree::size() const noexcept {
    return size_;
}

const std::vector<TypeCode>& BPlusTree::key_types() const noexcept {
    return key_types_;
}

bool BPlusTree::insert(const Key& key, std::int64_t rid) {
    IndexEntry entry{key, rid};
    std::unique_ptr<Node> new_root;
    const bool root_may_split =
        root_->leaf ? root_->entries.size() >= kLeafMax
                    : root_->entries.size() >= kInternalMax;
    if (root_may_split) {
        new_root = make_internal();
    }
    InsertOutcome outcome =
        insert_recursive(root_.get(), std::move(entry), key_types_);
    if (!outcome.inserted) {
        return false;
    }
    if (outcome.split) {
        new_root->entries.push_back(std::move(outcome.promoted));
        new_root->children.push_back(std::move(root_));
        new_root->children.push_back(std::move(outcome.right));
        root_ = std::move(new_root);
    }
    ++size_;
    return true;
}

bool BPlusTree::contains(const Key& key, std::int64_t rid) const {
    const IndexEntry target{key, rid};
    const Cursor cursor = seek_entry(*root_, target, key_types_);
    if (cursor.position >= cursor.leaf->entries.size()) {
        return false;
    }
    return compare_entry(cursor.leaf->entries[cursor.position], target,
                         key_types_) == 0;
}

bool BPlusTree::erase(const Key& key, std::int64_t rid) {
    const IndexEntry target{key, rid};
    Node* node = root_.get();
    std::vector<Node*> path;
    std::vector<std::size_t> child_indices;
    while (!node->leaf) {
        const std::size_t child =
            child_index_for_entry(*node, target, key_types_);
        path.push_back(node);
        child_indices.push_back(child);
        node = node->children[child].get();
    }
    const std::size_t position =
        leaf_position_for_entry(*node, target, key_types_);
    if (position >= node->entries.size() ||
        compare_entry(node->entries[position], target, key_types_) != 0) {
        return false;
    }
    node->entries.erase(
        node->entries.begin() + static_cast<std::ptrdiff_t>(position));
    --size_;
    rebalance_after_delete(root_, node, path, child_indices, key_types_);
    return true;
}

std::vector<std::int64_t> BPlusTree::lookup(
    const Key& key, std::optional<std::size_t> limit) const {
    std::vector<std::int64_t> result;
    if (limit.has_value() && *limit == 0) {
        return result;
    }
    Cursor cursor = seek_key(*root_, key, key_types_, false);
    if (limit.has_value()) {
        result.reserve(std::min(*limit, size_));
    }
    while (cursor.leaf != nullptr) {
        if (cursor.position >= cursor.leaf->entries.size()) {
            cursor.leaf = cursor.leaf->next;
            cursor.position = 0;
            continue;
        }
        const IndexEntry& entry = cursor.leaf->entries[cursor.position];
        if (compare_keys(entry.key, key, key_types_, true) != 0) {
            break;
        }
        result.push_back(entry.rid);
        if (limit.has_value() && result.size() >= *limit) {
            break;
        }
        ++cursor.position;
    }
    return result;
}

std::vector<std::int64_t> BPlusTree::prefix_lookup(
    const Key& prefix, std::optional<std::size_t> limit) const {
    std::vector<std::int64_t> result;
    if (limit.has_value() && *limit == 0) {
        return result;
    }
    Cursor cursor = seek_prefix(*root_, prefix, key_types_, false);
    if (limit.has_value()) {
        result.reserve(std::min(*limit, size_));
    }
    while (cursor.leaf != nullptr) {
        if (cursor.position >= cursor.leaf->entries.size()) {
            cursor.leaf = cursor.leaf->next;
            cursor.position = 0;
            continue;
        }
        const IndexEntry& entry = cursor.leaf->entries[cursor.position];
        if (compare_key_prefix(entry.key, prefix, key_types_,
                               prefix.size()) != 0) {
            break;
        }
        result.push_back(entry.rid);
        if (limit.has_value() && result.size() >= *limit) {
            break;
        }
        ++cursor.position;
    }
    return result;
}

std::vector<std::int64_t> BPlusTree::prefix_range(
    std::size_t prefix_len, const std::optional<Key>& low,
    const std::optional<Key>& high, bool low_inclusive, bool high_inclusive,
    std::optional<std::size_t> limit) const {
    std::vector<std::int64_t> result;
    if (limit.has_value() && *limit == 0) {
        return result;
    }
    Cursor cursor =
        low.has_value()
            ? seek_prefix(*root_, *low, key_types_, !low_inclusive)
            : leftmost_cursor(*root_);
    if (limit.has_value()) {
        result.reserve(std::min(*limit, size_));
    }
    while (cursor.leaf != nullptr) {
        if (cursor.position >= cursor.leaf->entries.size()) {
            cursor.leaf = cursor.leaf->next;
            cursor.position = 0;
            continue;
        }
        const IndexEntry& entry = cursor.leaf->entries[cursor.position];
        if (high.has_value()) {
            const int order =
                compare_key_prefix(entry.key, *high, key_types_, prefix_len);
            if (high_inclusive ? order > 0 : order >= 0) {
                break;
            }
        }
        result.push_back(entry.rid);
        if (limit.has_value() && result.size() >= *limit) {
            break;
        }
        ++cursor.position;
    }
    return result;
}

std::vector<std::int64_t> BPlusTree::range(
    const std::optional<Key>& low, const std::optional<Key>& high,
    bool low_inclusive, bool high_inclusive,
    std::optional<std::size_t> limit) const {
    std::vector<std::int64_t> result;
    if (limit.has_value() && *limit == 0) {
        return result;
    }
    Cursor cursor =
        low.has_value()
            ? seek_key(*root_, *low, key_types_, !low_inclusive)
            : leftmost_cursor(*root_);
    if (limit.has_value()) {
        result.reserve(std::min(*limit, size_));
    }
    while (cursor.leaf != nullptr) {
        if (cursor.position >= cursor.leaf->entries.size()) {
            cursor.leaf = cursor.leaf->next;
            cursor.position = 0;
            continue;
        }
        const IndexEntry& entry = cursor.leaf->entries[cursor.position];
        if (high.has_value()) {
            const std::int64_t order =
                compare_keys(entry.key, *high, key_types_, true);
            if (high_inclusive ? order > 0 : order >= 0) {
                break;
            }
        }
        result.push_back(entry.rid);
        if (limit.has_value() && result.size() >= *limit) {
            break;
        }
        ++cursor.position;
    }
    return result;
}

void BPlusTree::for_each_entry(
    const std::function<void(const IndexEntry&)>& visitor) const {
    if (size_ == 0) {
        return;
    }
    for (Node* leaf = leftmost_cursor(*root_).leaf; leaf != nullptr;
         leaf = leaf->next) {
        for (const IndexEntry& entry : leaf->entries) {
            visitor(entry);
        }
    }
}

}  // namespace db_hotpath
